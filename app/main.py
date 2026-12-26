from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import (builder, cables, clab, decode, fwpanel, incidents, labfetch, labio, labs, memory, pcap,
               reconnect, updates)
from .capture import manager
from .console import bridge

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _version() -> str:
    """The image's version: "0.1.0" (a release), "edge-abc1234" (built from main), "dev" (built locally)."""
    try:
        return (Path(__file__).resolve().parent.parent / "VERSION").read_text().strip() or "dev"
    except OSError:
        return "dev"


VERSION = _version()

app = FastAPI(title="Network Incidents Lab", version=VERSION)


def _lab(lab_id: str) -> dict:
    try:
        return labs.get_lab(lab_id)
    except labs.LabBroken as e:
        raise HTTPException(422, str(e))
    except labs.LabNotFound:
        raise HTTPException(404, "lab not found")


@app.exception_handler(Exception)
async def unexpected(request: Request, exc: Exception):
    """A bug, not the learner's fault: say so in words (the server log gets the traceback)."""
    return JSONResponse({"detail": "Something went wrong inside the app. Try again; if it keeps happening, "
                                   "its log has the details: docker logs netincidentlab"}, status_code=500)


@app.get("/api/health")
async def health():
    rc, out = await clab.run("containerlab", "version")
    return {"version": VERSION, "demo": clab.DEMO, "labs_dir": str(labs.LABS_DIR),
            "containerlab": out.strip() if rc == 0 else None}


@app.get("/api/update")
async def update():
    """Is a newer release out? (app/updates.py: asks GitHub at most once a day)"""
    return await updates.state(VERSION)


@app.get("/api/labs")
async def list_labs():
    return labs.list_labs()


@app.get("/api/labs/{lab_id}")
async def get_lab(lab_id: str):
    return _lab(lab_id)


@app.get("/api/labs/{lab_id}/status")
async def status(lab_id: str):
    lab = _lab(lab_id)
    states = await clab.node_states(lab)
    job = clab.jobs.get(lab_id)
    busy = bool(job and job.get("state") == "running")  # cables come and go mid-deploy
    mem = memory.for_lab(lab, states)
    if mem["low"]:  # what could be destroyed to make room
        mem["running"] = await clab.running_labs(except_for=lab["name"])
    return {"nodes": states, "job": job, "recording": pcap.status(lab_id), "memory": mem,
            # running devices whose cables are gone (Docker/PC restarted): "r1:eth1", …
            "disconnected": [] if busy else await clab.missing_links(lab, states)}


@app.on_event("startup")
async def _start_watcher():
    asyncio.create_task(reconnect.watch())  # cables back after Docker/the PC restarted


@app.post("/api/labs/{lab_id}/{action}")
async def lab_action(lab_id: str, action: str):
    if action not in ("deploy", "destroy", "reconnect"):
        raise HTTPException(404)
    lab = _lab(lab_id)
    if action == "reconnect":  # the devices stay; their cables and start commands come back
        try:
            return reconnect.start(lab)
        except RuntimeError as e:
            raise HTTPException(409, str(e))
    incidents.stop(lab_id)  # a manual deploy/destroy ends any incident
    await pcap.stop_lab(lab)  # containers are about to be replaced
    clab.forget_links(lab_id)
    cables.forget(lab_id)
    if action == "destroy":
        await manager.stop_lab(lab_id)
    try:
        return clab.start_job(lab_id, action, lab["topology_path"])
    except RuntimeError as e:
        raise HTTPException(409, str(e))


# ---------- incidents ----------

def _incident_call(fn, *args):
    try:
        return fn(*args)
    except incidents.IncidentError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:  # job already running
        raise HTTPException(409, str(e))


@app.get("/api/labs/{lab_id}/incidents")
async def list_incidents(lab_id: str):
    return incidents.list_for(_lab(lab_id))


@app.get("/api/labs/{lab_id}/incident")
async def incident_state(lab_id: str):
    _lab(lab_id)
    return incidents.public_state(lab_id)


@app.post("/api/labs/{lab_id}/incidents/{incident_id}/start")
async def incident_start(lab_id: str, incident_id: str):
    lab = _lab(lab_id)
    await manager.stop_lab(lab_id)  # the redeploy kills any running capture
    await pcap.stop_lab(lab)
    clab.forget_links(lab_id)
    cables.forget(lab_id)
    return _incident_call(incidents.start, lab, incident_id)


# ---------- lab builder ----------

async def _require_stopped(lab_id: str) -> None:
    """Changing or deleting a lab while it runs would orphan its containers."""
    try:
        lab = labs.get_lab(lab_id)
    except labs.LabNotFound:
        return
    job = clab.jobs.get(lab_id)
    running = [n for n, s in (await clab.node_states(lab)).items() if s == "running"]
    if running or (job and job.get("state") == "running"):
        raise HTTPException(409, "this lab is running. Destroy it first.")


@app.get("/api/builder/labs/{lab_id}")
async def builder_get(lab_id: str):
    return builder.drawing_for(_lab(lab_id))


@app.post("/api/builder/labs")
async def builder_save(body: dict):
    replace = body.get("replace")
    if replace:
        await _require_stopped(str(replace))
    try:
        return {"id": builder.save(body)}
    except (builder.BuildError, ValueError, TypeError) as e:
        raise HTTPException(400, str(e))


@app.delete("/api/builder/labs/{lab_id}")
async def builder_delete(lab_id: str):
    await _require_stopped(lab_id)
    try:
        builder.delete(lab_id)
    except builder.BuildError as e:
        raise HTTPException(400, str(e))
    return None


# ---------- download / import a lab ----------

@app.get("/api/labs/{lab_id}/export")
async def lab_export(lab_id: str):
    _lab(lab_id)
    try:
        data = labio.export_zip(lab_id)
    except labio.LabIOError as e:
        raise HTTPException(404, str(e))
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{lab_id}.zip"'})


@app.post("/api/import")
async def lab_import_stage(request: Request, filename: str = "lab.zip"):
    """Body: the raw file (.zip or .clab.yml). Returns a preview to confirm."""
    if int(request.headers.get("content-length") or 0) > labio.MAX_UPLOAD:
        raise HTTPException(413, "file too big (max 20 MB)")
    data = b""
    async for chunk in request.stream():
        data += chunk
        if len(data) > labio.MAX_UPLOAD:
            raise HTTPException(413, "file too big (max 20 MB)")
    try:
        return labio.stage(data, filename)
    except (labio.LabIOError, labs.LabNotFound) as e:
        raise HTTPException(400, str(e) or "not a lab")


@app.post("/api/import-link")
async def lab_import_link(body: dict):
    """Body: {"url": a lab folder link on GitHub (Network Incidents' labs only)}. Same preview as an upload."""
    try:
        return await asyncio.to_thread(labfetch.stage_from_link, str(body.get("url", "")))
    except (labio.LabIOError, labs.LabNotFound) as e:
        raise HTTPException(400, str(e) or "not a lab")


@app.post("/api/import/{token}")
async def lab_import_confirm(token: str, body: dict):
    try:
        return {"id": labio.confirm(token, str(body.get("id", "")))}
    except labio.LabIOError as e:
        raise HTTPException(400, str(e))


# ---------- record a device to a .pcapng for Wireshark ----------

@app.post("/api/labs/{lab_id}/nodes/{node}/pcap/{action}")
async def pcap_action(lab_id: str, node: str, action: str):
    lab = _lab(lab_id)
    try:
        if action == "start":
            return await pcap.start(lab, node)
        if action == "stop":
            p = await pcap.stop(lab, node)
            return {"download": f"/api/labs/{lab_id}/nodes/{node}/pcap", "bytes": p.stat().st_size}
    except pcap.PcapError as e:
        raise HTTPException(400, str(e))
    raise HTTPException(404)


@app.get("/api/labs/{lab_id}/nodes/{node}/pcap")
async def pcap_download(lab_id: str, node: str):
    lab = _lab(lab_id)
    try:
        p = pcap.download_path(lab, node)
    except pcap.PcapError as e:
        raise HTTPException(404, str(e))
    return FileResponse(p, media_type="application/vnd.tcpdump.pcap", filename=p.name)


# ---------- firewall panel (a GUI over the firewall CLI) ----------

@app.get("/api/labs/{lab_id}/nodes/{node}/firewall")
async def firewall_state(lab_id: str, node: str):
    try:
        return await fwpanel.state(_lab(lab_id), node)
    except fwpanel.PanelError as e:
        raise HTTPException(400, str(e))


@app.post("/api/labs/{lab_id}/nodes/{node}/firewall")
async def firewall_configure(lab_id: str, node: str, body: dict):
    lab = _lab(lab_id)
    try:
        result = await fwpanel.configure(lab, node, body.get("lines"))
        result["state"] = await fwpanel.state(lab, node)
    except fwpanel.PanelError as e:
        raise HTTPException(400, str(e))
    return result


# ---------- power a device off / on ----------

# ---------- cable actions (right-click a cable) ----------

@app.get("/api/labs/{lab_id}/cables")
async def cables_state(lab_id: str):
    """Cables netincidentlab unplugged or slowed: {link id: {unplugged, delay, loss}}."""
    return await cables.state(_lab(lab_id))


@app.post("/api/labs/{lab_id}/cables/{link_id}")
async def cables_change(lab_id: str, link_id: int, body: dict):
    """Body: any of {"unplugged": bool, "delay": ms each way, "loss": percent}."""
    st = incidents.active.get(lab_id)
    if st and st["state"] in ("starting", "live") and ("delay" in body or "loss" in body):
        # An incident may have slowed a cable itself (hidden, inside the devices);
        # changing delay/loss here would overwrite it. Unplugging is still fine.
        raise HTTPException(409, "Slowing cables down is off while an incident runs. Unplugging still works.")
    try:
        return await cables.change(_lab(lab_id), link_id, body)
    except cables.CableError as e:
        raise HTTPException(409, str(e))


@app.post("/api/labs/{lab_id}/nodes/{node}/power/{action}")
async def node_power(lab_id: str, node: str, action: str):
    lab = _lab(lab_id)
    if action not in ("on", "off"):
        raise HTTPException(404)
    if not any(n["id"] == node for n in lab["nodes"]):  # only devices in the topology
        raise HTTPException(404, "no such device in this lab")
    cabled = clab.cabled(lab, node)
    st = incidents.active.get(lab_id)
    if cabled and st and st["state"] in ("starting", "live"):
        # restarting it would reload its startup config and undo the incident's fault
        raise HTTPException(409, f"Turning {node} off and on is off while an incident runs.")
    job = clab.jobs.get(lab_id)
    if cabled and job and job["state"] == "running":
        raise HTTPException(409, f"a {job['action']} is running for this lab; try again in a moment")
    rc, out = await clab.power(lab, node, action == "on")
    if rc != 0:
        raise HTTPException(400, out.strip()[-300:] or f"couldn't turn {node} {action}")
    clab.forget_links(lab_id)
    if cabled and action == "on":
        # Docker starts it without its cables: make them again, and its start commands
        try:
            reconnect.start(lab, {node})
        except RuntimeError:
            pass  # the watcher gets it
    return {"node": node, "power": action}


@app.post("/api/labs/{lab_id}/incident/check")
async def incident_check(lab_id: str):
    lab = _lab(lab_id)
    try:
        return await incidents.check(lab)
    except incidents.IncidentError as e:
        raise HTTPException(400, str(e))


@app.post("/api/labs/{lab_id}/incident/{action}")
async def incident_action(lab_id: str, action: str):
    _lab(lab_id)
    if action == "hint":
        return _incident_call(incidents.hint, lab_id)
    if action == "reveal":
        return _incident_call(incidents.reveal, lab_id)
    if action == "stop":
        incidents.stop(lab_id)
        return None
    raise HTTPException(404)


@app.get("/api/progress")
async def progress():
    return incidents.progress()


@app.websocket("/ws/console/{lab_id}/{node}")
async def console_ws(ws: WebSocket, lab_id: str, node: str, shell: int = 0, cli: str = ""):
    try:
        lab = labs.get_lab(lab_id)
    except labs.LabNotFound:
        await ws.close(code=4404)
        return
    # Only nodes defined in the lab topology can be exec'd into.
    n = next((x for x in lab["nodes"] if x["id"] == node), None)
    if not n:
        await ws.close(code=4404)
        return
    cmd = ["sh"] if shell else n["console"]
    if cli == "pc":  # any host: the PC console (app/pcconsole.py)
        if n["role"] != "host":
            await ws.close(code=4400)
            return
        cmd = ["pc"]
    elif cli:  # the other console of one of our routers: Classic CLI or FRR's vtysh
        if cli not in ("classic", "vtysh") or n["role"] != "router" or not labs.is_our_router(n):
            await ws.close(code=4400)
            return
        cmd = [cli]
    local = None
    if cmd == ["pc"]:  # runs here and drives the host with `docker exec` (hosts have no Python)
        if n["role"] != "host":
            await ws.close(code=4400)
            return
        local = [sys.executable, "-m", "app.pcconsole", n["container"], n["id"], lab["id"]]
    await ws.accept()
    await bridge(ws, n["container"], cmd, local)


@app.post("/api/decode")
async def decode_packet(request: Request):
    """Decode one captured frame (base64 `raw` from a capture event) into readable layers."""
    try:
        body = await request.json()
        raw = base64.b64decode(str(body.get("raw", "")), validate=True)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, "send {\"raw\": \"<base64 frame>\"}")
    if not raw or len(raw) > 4096:
        raise HTTPException(400, "frame missing or too long")
    return decode.decode(raw)


@app.websocket("/ws/capture/{lab_id}")
async def capture_ws(ws: WebSocket, lab_id: str):
    try:
        lab = labs.get_lab(lab_id)
    except labs.LabNotFound:
        await ws.close(code=4404)
        return
    await ws.accept()
    cap, q, warnings = await manager.subscribe(lab)
    try:
        for w in warnings:
            await ws.send_json({"warning": w})

        async def drain_client():
            # We don't expect messages; this just notices disconnects.
            while True:
                await ws.receive_text()

        reader = asyncio.create_task(drain_client())
        while not reader.done():
            try:
                ev = await asyncio.wait_for(q.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            await ws.send_json(ev)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        await manager.unsubscribe(lab_id, q)


class RevalidatingStaticFiles(StaticFiles):
    """Make browsers check for a newer UI on every load (a cheap 304 when unchanged).

    Without Cache-Control, browsers cache heuristically and keep showing the old
    UI after netincidentlab is updated, until the user hard-refreshes."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/", RevalidatingStaticFiles(directory=WEB_DIR, html=True), name="web")
