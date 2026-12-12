from typing import Optional

from packaging.version import parse as parse_version

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from uptime_kuma_api import Event, UptimeKumaApi, UptimeKumaException

from schemas.monitor import Monitor, MonitorUpdate, MonitorTag
from schemas.api import API
from utils.beats import recent_beats
from utils.deps import get_current_user
from utils.kuma import KumaTimeout
from utils.traceroute import monitor_host, tracer
from config import settings
from config import logger as logging


router = APIRouter(redirect_slashes=True)


# Declared before /{monitor_id}, which would otherwise take "beats" as an id.
@router.get("/beats", description=(
    "Recent beats of many monitors in one request, from the beats Uptime Kuma "
    "already pushed to the connection: no call to Kuma. ids: comma-separated "
    "monitor ids, all monitors when left out. Monitors listed in `partial` "
    "have a window longer than the history Kuma sent; ask "
    "/monitors/{id}/beats for those."))
def monitors_beats(hours: float = Query(1, gt=0), ids: Optional[str] = None,
                   cur_user: API = Depends(get_current_user)):
    try:
        wanted = None if ids is None else {int(i) for i in ids.split(",") if i.strip()}
    except ValueError:
        raise HTTPException(422, {"message": "ids must be comma-separated monitor ids"})
    try:
        beats, partial, unknown = recent_beats(cur_user['api'], hours, wanted)
    except KumaTimeout as e:
        logging.fatal(e)
        raise HTTPException(504, {"error": "Uptime Kuma did not send the monitor list in time, try again"})
    except Exception as e:
        logging.fatal(e)
        raise HTTPException(500, str(e))
    return {
        "monitor_beats": {str(mid): b for mid, b in beats.items()},
        "partial": partial,
        "not_found": unknown,
    }


def _monitor_list(api) -> dict:
    """Kuma's pushed monitor list (id -> monitor), with no call to Kuma."""
    api._get_event_data(Event.MONITOR_LIST)  # waits for it, up to KUMA_CALL_TIMEOUT
    return {int(k): v for k, v in (api._event_data.get(Event.MONITOR_LIST) or {}).items()}


def _trace_entry(mid: int, monitor: dict, host: Optional[str]) -> dict:
    entry = {"monitor_id": mid, "name": monitor.get("name"), "host": host}
    if host is None:
        entry["status"] = "no_host"
        return entry
    latest = tracer.latest(host)
    entry["status"] = "running" if tracer.running(host) else ("done" if latest else "pending")
    entry["trace"] = latest
    return entry


@router.get("/traceroutes", description=(
    "The latest traceroute from this Kuma's network to each monitor's host. "
    "Hosts whose trace is older than TRACEROUTE_INTERVAL (or never traced) are "
    "traced again in the background, so poll it: the first answer has status "
    "`pending` for them. ids: comma-separated monitor ids, all monitors when "
    "left out. Monitors without a host (push, group) have status `no_host`."))
def monitors_traceroutes(ids: Optional[str] = None, cur_user: API = Depends(get_current_user)):
    try:
        wanted = None if ids is None else {int(i) for i in ids.split(",") if i.strip()}
    except ValueError:
        raise HTTPException(422, {"message": "ids must be comma-separated monitor ids"})
    try:
        monitors = _monitor_list(cur_user['api'])
    except KumaTimeout as e:
        logging.fatal(e)
        raise HTTPException(504, {"error": "Uptime Kuma did not send the monitor list in time, try again"})
    hosts = {mid: monitor_host(m) for mid, m in monitors.items()}
    if wanted is None:
        tracer.forget_except(h for h in hosts.values() if h)
        chosen = sorted(monitors)
    else:
        chosen = sorted(wanted & set(monitors))
    started = tracer.refresh(hosts[mid] for mid in chosen if hosts[mid] and monitors[mid].get("active", True))
    return {
        "enabled": settings.TRACEROUTE_INTERVAL > 0,
        "interval_s": settings.TRACEROUTE_INTERVAL,
        "started": len(started),
        "traceroutes": [_trace_entry(mid, monitors[mid], hosts[mid]) for mid in chosen],
        "not_found": sorted(wanted - set(monitors)) if wanted is not None else [],
    }


@router.get("", description="Get all Monitors")
def get_monitors(cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    try :
        return {"monitors":  api.get_monitors()}
    except Exception as e :
        logging.fatal(e)
        raise HTTPException(500, str(e))

@router.get("/{monitor_id}", description="Get Monitor By ID")
def get_monitor(monitor_id:int=Path(...) , cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
 
    if monitor_id :
        try:
            monitor = api.get_monitor(monitor_id)
        except UptimeKumaException as e:
            logging.info(e)
            raise HTTPException(404, {"message": "Monitor not found !"})
        except Exception as e :
            logging.fatal(e)
            raise HTTPException(500, str(e))

        return {"monitor": monitor }

    raise HTTPException(404, {"message": "Monitor not found !"})


# Uptime Kuma added a monitor timeout in 1.23; older versions time out at 80%
# of the interval and have no field for it.
TIMEOUT_SINCE = "1.23.0"


def beat_compat(b: dict) -> dict:
    """A beat as before uptime_kuma_api 1.0, whose callers read `status` as a
    bool: true when up (as /monitors/beats has it). 1.0 made it 0 down, 1 up,
    2 pending, 3 maintenance; that is in `status_code`."""
    code = b.get("status")
    code = getattr(code, "value", code)
    if isinstance(code, bool):
        code = int(code)
    out = {**b, "status": code == 1, "status_code": code}
    if "important" in b:
        out["important"] = bool(getattr(b["important"], "value", b["important"]))
    return out


def supports_timeout(api) -> bool:
    try:
        return parse_version(str(api.version)) >= parse_version(TIMEOUT_SINCE)
    except Exception:
        return False


@router.post("", description="Create a Monitor")
def create_monitor(monitor: Monitor,cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    data = monitor.dict()
    # uptime_kuma_api sends the timeout only to Kuma 1.23+, which has it.
    # Left out, it is its default (48 s), as Kuma's own is interval x 0.8.
    if data.get("timeout") is None:
        data.pop("timeout", None)
    try:
        resp = api.add_monitor(**data)
    except TypeError as e:
        logging.error(e)
        raise HTTPException(422, str(e) )
    except Exception as e :
        logging.fatal(e)
        raise HTTPException(500, str(e))

    return resp

@router.patch("/{monitor_id}", description="Update a specific Monitor")
def update_monitor(monitor: MonitorUpdate,monitor_id:int=Path(...) ,cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    try:
        data = monitor.dict(exclude_unset=True)
        if "timeout" in data and not supports_timeout(api):
            data.pop("timeout")
        resp = api.edit_monitor(id_=monitor_id, **data)
    except UptimeKumaException as e:
        logging.info(e)
        raise HTTPException(404, {"message": "Monitor not found !"})
    except TypeError as e:
        logging.error(e)
        raise HTTPException(422, str(e) )
    except Exception as e :
        logging.fatal(e)
        raise HTTPException(500, str(e))

    return {**resp, "monitor_data":monitor.dict(exclude_unset=True)}

@router.delete("/{monitor_id}", description="Delete a specific Monitor")
def delete_monitor(monitor_id:int=Path(...) ,cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    try:
        # kinda dumb the api doesnt check if th id exists he just sends an event
        resp = api.delete_monitor(monitor_id)
    except UptimeKumaException as e:
        logging.info(e)
        raise HTTPException(404, {"message": "Monitor not found !"})
    except Exception as e :
        logging.fatal(e)
        raise HTTPException(500, str(e))

    return resp

@router.post("/{monitor_id}/pause", description="Pause a specific Monitor")
def pause_monitor(monitor_id:int=Path(...) ,cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    try:
        resp = api.pause_monitor(monitor_id)
    except UptimeKumaException as e:
        logging.info(e)
        raise HTTPException(404, {"message": "Monitor not found !"})
    except Exception as e :
        logging.fatal(e)
        raise HTTPException(500, str(e))

    return resp



@router.post("/{monitor_id}/resume", description="Resume a specific Monitor")
def resume_monitor(monitor_id:int=Path(...) ,cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    try:
        resp = api.resume_monitor(monitor_id)
    except UptimeKumaException as e:
        logging.info(e)
        raise HTTPException(404, {"message": "Monitor not found !"})
    except Exception as e :
        logging.fatal(e)
        raise HTTPException(500, str(e))

    return resp


@router.get("/{monitor_id}/beats", description="Get Monitor Beats in the last N hours ( by default its 1 hour) ")
def monitor_beats(monitor_id:int=Path(...), hours:float=1 , cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    if monitor_id :
        try:
            monitor = api.get_monitor_beats(monitor_id, hours)
        except UptimeKumaException as e:
            logging.info(e)
            raise HTTPException(404, {"message": "Monitor not found !"})
        except Exception as e :
            logging.fatal(e)
            raise HTTPException(500, str(e))

        if monitor :
            return {"monitor_beats": [beat_compat(b) for b in monitor]}
        
        raise HTTPException(404, {"message": "Monitor not found !"})

    raise HTTPException(404, {"message": "Monitor not found !"})


# to be implemented 
# api.get_monitor_tags   api.edit_monitor_tags api.delete_monitor_tags


@router.post("/{monitor_id}/tag", description="Add an already created tag to a specific monitor")
def add_monitor_tag(tag: MonitorTag ,monitor_id:int=Path(...),  cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    if monitor_id :
        try:
            msg = api.add_monitor_tag(monitor_id=monitor_id, **tag.dict())
        except UptimeKumaException as e:
            logging.info(e)
            raise HTTPException(404, {"message": "Monitor or Tag not found !"})
        except Exception as e :
            logging.fatal(e)
            raise HTTPException(500, str(e))


        return msg
    
    raise HTTPException(404, {"message": "Monitor not found !"})

@router.delete("/{monitor_id}/tag", description="Delete a tag from a specific monitor")
def delete_monitor_tag(tag: MonitorTag ,monitor_id:int=Path(...),  cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    if monitor_id :
        try:
            msg = api.delete_monitor_tag(monitor_id=monitor_id, **tag.dict())
        except UptimeKumaException as e:
            logging.info(e)
            raise HTTPException(404, {"message": "Monitor or Tag not found !"})
        except Exception as e :
            logging.fatal(e)
            raise HTTPException(500, str(e))


        return msg
    
    raise HTTPException(404, {"message": "Monitor not found !"})


@router.get("/{monitor_id}/traceroute", description=(
    "The latest traceroute from this Kuma's network to the monitor's host. "
    "fresh=true traces it now and waits for the result (up to about a minute)."))
def monitor_traceroute(monitor_id: int = Path(...), fresh: bool = False,
                       cur_user: API = Depends(get_current_user)):
    try:
        monitors = _monitor_list(cur_user['api'])
    except KumaTimeout as e:
        logging.fatal(e)
        raise HTTPException(504, {"error": "Uptime Kuma did not send the monitor list in time, try again"})
    monitor = monitors.get(monitor_id)
    if monitor is None:
        raise HTTPException(404, {"message": "Monitor not found !"})
    host = monitor_host(monitor)
    if host is None:
        raise HTTPException(422, {"message": "This monitor has no host to trace"})
    if fresh:
        if settings.TRACEROUTE_INTERVAL <= 0:
            raise HTTPException(503, {"error": "Traceroutes are off (TRACEROUTE_INTERVAL=0)"})
        try:
            tracer.trace_now(host)
        except TimeoutError as e:
            raise HTTPException(504, {"error": str(e)})
    elif tracer.latest(host) is None:
        tracer.refresh([host])
    return _trace_entry(monitor_id, monitor, host)
