import os
import sys
import json
import asyncio
import subprocess
import tempfile
import ipaddress
import socket
from urllib.parse import quote, urlparse
import requests
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, FileResponse, JSONResponse
from scapy.all import IP, TCP, UDP, ICMP, wrpcap

# Try loading environment variables from .env
ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
if os.path.exists(ENV_PATH):
    with open(ENV_PATH, "r") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                key_val = line.split("=", 1)
                if len(key_val) == 2:
                    k = key_val[0].strip()
                    v = key_val[1].strip().strip('"').strip("'")
                    os.environ[k] = v

REQUIRED_ENV_KEYS = [
    "ADMIN_PASSWORD",
    "ANALYST_PASSWORD",
    "OFFICER_PASSWORD",
    "NUMVERIFY_API_KEY",
    "WASSENGER_API_KEY",
    "SIGNAL_API_URL",
    "SIGNAL_NUMBER",
    "MISP_URL",
    "MISP_API_KEY",
    "SPLUNK_HEC_HOST",
    "SPLUNK_HEC_TOKEN",
    "SLACK_WEBHOOK_URL",
]

missing_on_boot = [k for k in REQUIRED_ENV_KEYS if not os.getenv(k)]
if missing_on_boot:
    print(f"[FCSA Config] Missing live env vars ({len(missing_on_boot)}/{len(REQUIRED_ENV_KEYS)}): {', '.join(missing_on_boot)}")
    print(f"[FCSA Config] Copy .env.example to .env and populate real credentials. No fallback/sandbox mode is active.")
else:
    print("[FCSA Config] All live environment variables are set.")

# Ensure holehe dependency is programmatically installed on startup
try:
    import holehe
except ImportError:
    print("[FCSA Startup] holehe dependency is missing. Installing...")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "holehe"])
        print("[FCSA Startup] holehe installed successfully.")
    except Exception as e:
        print(f"[FCSA Startup] Failed to install holehe: {str(e)}")

app = FastAPI(title="FCSA Cyber Forensics Backend", version="1.0")

# Setup CORS for Vite React app on port 5173
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

NUMVERIFY_API_KEY = os.getenv("NUMVERIFY_API_KEY")
WASSENGER_API_KEY = os.getenv("WASSENGER_API_KEY")
SIGNAL_API_URL = os.getenv("SIGNAL_API_URL")
SIGNAL_NUMBER = os.getenv("SIGNAL_NUMBER")

_wassenger_session = requests.Session()
if WASSENGER_API_KEY:
    _wassenger_session.headers.update({"Token": WASSENGER_API_KEY})

def wassenger_request(method: str, url: str, retries: int = 4, **kwargs):
    """Execute a live Wassenger API request with keep-alive pooling and retry on transient ConnectTimeout."""
    last_exc = None
    for attempt in range(retries):
        try:
            return _wassenger_session.request(method, url, timeout=(4.0, 15.0), **kwargs)
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError) as exc:
            last_exc = exc
            if attempt < retries - 1:
                import time
                time.sleep(0.4)
    raise last_exc

@app.get("/")
def read_root():
    return {"status": "online", "message": "FCSA Core API Server is active."}

@app.get("/api/health/integrations")
def integrations_health():
    """Live configuration status for every integration (never returns secret values)."""
    return {
        "env_file_present": os.path.exists(ENV_PATH),
        "mode": "live_only",
        "integrations": {
            "auth": {
                "configured": all(os.getenv(k) for k in ("ADMIN_PASSWORD", "ANALYST_PASSWORD", "OFFICER_PASSWORD")),
                "missing": [k for k in ("ADMIN_PASSWORD", "ANALYST_PASSWORD", "OFFICER_PASSWORD") if not os.getenv(k)],
            },
            "numverify": {"configured": bool(os.getenv("NUMVERIFY_API_KEY"))},
            "wassenger": {"configured": bool(os.getenv("WASSENGER_API_KEY"))},
            "signal": {
                "configured": bool(os.getenv("SIGNAL_API_URL") and os.getenv("SIGNAL_NUMBER")),
                "missing": [k for k in ("SIGNAL_API_URL", "SIGNAL_NUMBER") if not os.getenv(k)],
            },
            "misp": {
                "configured": bool(os.getenv("MISP_URL") and os.getenv("MISP_API_KEY")),
                "missing": [k for k in ("MISP_URL", "MISP_API_KEY") if not os.getenv(k)],
            },
            "splunk": {
                "configured": bool(os.getenv("SPLUNK_HEC_HOST") and os.getenv("SPLUNK_HEC_TOKEN")),
                "missing": [k for k in ("SPLUNK_HEC_HOST", "SPLUNK_HEC_TOKEN") if not os.getenv(k)],
            },
            "slack": {"configured": bool(os.getenv("SLACK_WEBHOOK_URL"))},
        },
    }

# ─────────────────────────────────────────────────────────
#  0. AUTH — credentials stored in .env, never in source
# ─────────────────────────────────────────────────────────
@app.post("/api/auth/login")
async def auth_login(payload: dict):
    username = payload.get("username", "").strip().lower()
    password = payload.get("password", "")

    user_map = {
        "admin":   {"env_key": "ADMIN_PASSWORD",   "role": "admin"},
        "analyst": {"env_key": "ANALYST_PASSWORD",  "role": "analyst"},
        "officer": {"env_key": "OFFICER_PASSWORD",  "role": "officer"},
    }

    config = user_map.get(username)
    if not config:
        return {"success": False, "message": "Invalid credentials. Access denied."}

    stored = os.getenv(config["env_key"])
    if not stored:
        return {
            "success": False,
            "message": f"Server misconfiguration: {config['env_key']} not set in .env"
        }

    if password != stored:
        return {"success": False, "message": "Invalid credentials. Access denied."}

    return {"success": True, "username": username, "role": config["role"]}

def get_country_code(phone: str):
    if phone.startswith("91"):
        return "IN"
    if phone.startswith("1"):
        return "US"
    if phone.startswith("44"):
        return "GB"
    return "IN"

def is_valid_public_splunk_host(url: str) -> bool:
    """Validate a user-supplied Splunk HEC host URL and block internal/metadata IPs (SSRF protection)."""
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        if parsed.username or parsed.password:
            return False
        if parsed.hostname.lower() in ("localhost", "localhost.localdomain"):
            return False
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        if not infos:
            return False
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                return False
        return True
    except Exception:
        return False

def is_valid_slack_webhook(url: str) -> bool:
    """Strictly allow only official Slack incoming webhook HTTPS URLs (prevents SSRF)."""
    try:
        parsed = urlparse(url.strip())
        return (
            parsed.scheme == "https"
            and parsed.hostname == "hooks.slack.com"
            and parsed.path.startswith("/services/")
            and not parsed.username
            and not parsed.password
            and (parsed.port is None or parsed.port == 443)
        )
    except Exception:
        return False

# ─────────────────────────────────────────────────────────
#  1. LIVE OSINT & HOLEHE SCAN STREAM (Server-Sent Events)
# ─────────────────────────────────────────────────────────
async def run_osint_stream(target: str, auto_splunk: bool = False, auto_slack: bool = False, slack_webhook: str = "", client_splunk: bool = False):
    clean_target = target.replace("+", "").replace(" ", "").strip()
    
    yield "data: [+] Initializing FCSA OSINT footprint scanner...\n\n"
    await asyncio.sleep(0.1)
    
    carrier = "Unknown Carrier"
    circle = "Unknown Location"
    valid_carrier = None
    numverify_status = "unconfigured"
    
    # 1. Numverify Lookup
    if NUMVERIFY_API_KEY:
        yield "data: [+] Querying Numverify API database for active carrier footprint...\n\n"
        await asyncio.sleep(0.1)
        try:
            url = "http://apilayer.net/api/validate"
            res = requests.get(url, params={"access_key": NUMVERIFY_API_KEY, "number": clean_target}, timeout=8.0)
            if res.status_code == 200:
                data = res.json()
                if data.get("success") is False:
                    err_info = data.get("error", {}).get("info", "API returned an error.")
                    numverify_status = "error"
                    yield f"data: [-] Numverify API error: {err_info}\n\n"
                elif data.get("valid"):
                    carrier = data.get("carrier") or "Unknown Carrier"
                    circle = data.get("location") or "Unknown Location"
                    valid_carrier = True
                    numverify_status = "ok"
                    yield f"data: [+] Carrier Resolved: {carrier} | Location: {circle}\n\n"
                else:
                    valid_carrier = False
                    numverify_status = "ok"
                    yield "data: [-] Numverify: Number is reported as invalid.\n\n"
            elif res.status_code == 429:
                numverify_status = "error"
                yield "data: [-] Numverify Rate Limit (HTTP 429): Quota exceeded. Live lookup failed.\n\n"
            else:
                numverify_status = "error"
                yield f"data: [-] Numverify lookup failed (HTTP {res.status_code}).\n\n"
        except Exception as e:
            numverify_status = "error"
            yield f"data: [-] Numverify lookup network error: {type(e).__name__}.\n\n"
    else:
        yield "data: [-] NUMVERIFY_API_KEY is not configured in .env. Live carrier lookup unavailable.\n\n"

    # 2. Wassenger WhatsApp Lookup
    whatsapp_linked = False
    whatsapp_status = "unconfigured"
    whatsapp_detail = "Not checked (WASSENGER_API_KEY missing)"
    if WASSENGER_API_KEY:
        yield "data: [+] Querying Wassenger WhatsApp Registry for target number...\n\n"
        await asyncio.sleep(0.1)
        try:
            phone_e164 = f"+{clean_target}" if not clean_target.startswith("+") else clean_target
            url = "https://api.wassenger.com/v1/numbers/exists"
            headers = {"Content-Type": "application/json"}
            body = {"phone": phone_e164}
            res = wassenger_request("POST", url, json=body, headers=headers)
            if res.status_code in (200, 404):
                data = None
                try:
                    data = res.json()
                except Exception:
                    data = None
                entry = data[0] if isinstance(data, list) and len(data) > 0 else (data if isinstance(data, dict) else {})
                if "exists" in entry:
                    exists = entry.get("exists") is True
                    whatsapp_status = "ok"
                    if exists:
                        whatsapp_linked = True
                        is_biz = "Business" if entry.get("isBusiness") else "Personal"
                        whatsapp_detail = f"Active ({is_biz}) · WID: {entry.get('wid', '')}"
                        yield f"data: [+] Wassenger Resolved: WhatsApp active account found! ({whatsapp_detail})\n\n"
                    else:
                        whatsapp_detail = "No WhatsApp account registered"
                        yield "data: [-] Wassenger: Number not registered on WhatsApp.\n\n"
                else:
                    whatsapp_status = "error"
                    whatsapp_detail = f"Lookup failed (HTTP {res.status_code})"
                    yield f"data: [-] Wassenger: API returned HTTP {res.status_code}.\n\n"
            else:
                whatsapp_status = "error"
                whatsapp_detail = f"Lookup failed (HTTP {res.status_code})"
                yield f"data: [-] Wassenger: API returned HTTP {res.status_code}.\n\n"
        except Exception as e:
            whatsapp_status = "error"
            whatsapp_detail = f"Network error: {type(e).__name__}"
            yield f"data: [-] Wassenger lookup network error: {type(e).__name__}.\n\n"
    else:
        yield "data: [-] WASSENGER_API_KEY is not configured in .env. Live WhatsApp lookup unavailable.\n\n"

    # 3. Signal Lookup (bbernhard/signal-cli-rest-api: GET /v1/search/{sender}?numbers={target})
    signal_linked = False
    signal_status = "unconfigured"
    signal_detail = "Not checked (SIGNAL_API_URL / SIGNAL_NUMBER missing)"
    if SIGNAL_API_URL and SIGNAL_NUMBER:
        yield "data: [+] Querying Signal REST API gateway for registration status...\n\n"
        await asyncio.sleep(0.1)
        try:
            phone_e164 = f"+{clean_target}" if not clean_target.startswith("+") else clean_target
            sender_e164 = SIGNAL_NUMBER.strip()
            if not sender_e164.startswith("+"):
                sender_e164 = f"+{sender_e164}"
            url = f"{SIGNAL_API_URL.rstrip('/')}/v1/search/{quote(sender_e164, safe='')}"
            res = requests.get(
                url,
                params={"numbers": phone_e164},
                headers={"Bypass-Tunnel-Reminder": "true"},
                timeout=45.0,
            )
            if res.status_code == 200:
                data = res.json()
                entry = data[0] if isinstance(data, list) and len(data) > 0 else (data if isinstance(data, dict) else {})
                is_reg = entry.get("registered") is True
                signal_status = "ok"
                if is_reg:
                    signal_linked = True
                    signal_detail = "Active (Verified Signal Client)"
                    yield "data: [+] Signal Resolved: Active Signal target found!\n\n"
                else:
                    signal_detail = "Not registered on Signal"
                    yield "data: [-] Signal: Target is not registered on Signal network.\n\n"
            else:
                signal_status = "error"
                signal_detail = f"Lookup failed (HTTP {res.status_code})"
                yield f"data: [-] Signal REST API returned HTTP {res.status_code}.\n\n"
        except Exception as e:
            signal_status = "error"
            signal_detail = f"Connection error: {type(e).__name__}"
            yield f"data: [-] Signal lookup connection error: {type(e).__name__}.\n\n"
    else:
        missing_sig = [k for k in ("SIGNAL_API_URL", "SIGNAL_NUMBER") if not os.getenv(k)]
        signal_detail = f"Not checked ({', '.join(missing_sig)} missing)"
        yield f"data: [-] {', '.join(missing_sig)} not configured in .env. Live Signal lookup unavailable.\n\n"

    # 4. MISP Threat Intelligence Repository Cross-Reference
    misp_flagged = False
    misp_cases_count = 0
    misp_status_code = "unconfigured"
    misp_url = os.getenv("MISP_URL")
    misp_key = os.getenv("MISP_API_KEY")
    
    if misp_url and misp_key:
        yield "data: [+] Cross-referencing target with MISP Threat Intelligence repository...\n\n"
        await asyncio.sleep(0.1)
        try:
            from pymisp import ExpandedPyMISP
            misp = ExpandedPyMISP(misp_url, misp_key, ssl=False, debug=False, timeout=10.0)
            misp.requests_session.headers.update({"Bypass-Tunnel-Reminder": "true"})
            phone_e164 = f"+{clean_target}" if not clean_target.startswith("+") else clean_target
            
            search_res = misp.search(controller='attributes', value=phone_e164, limit=1)
            
            attributes = []
            if isinstance(search_res, dict):
                attributes = search_res.get("Attribute", [])
            elif isinstance(search_res, list):
                attributes = search_res
            
            misp_status_code = "ok"
            if len(attributes) > 0:
                misp_flagged = True
                misp_cases_count = len(attributes)
                yield f"data: [!] MISP MATCH FOUND: Target already reported in {misp_cases_count} incident event(s)!\n\n"
            else:
                yield "data: [+] MISP Lookup: No historical threat intelligence records found for this target.\n\n"
        except Exception as e:
            misp_status_code = "error"
            yield f"data: [-] MISP Cross-Reference failed: {str(e)}.\n\n"
            await asyncio.sleep(0.05)
    else:
        yield "data: [-] MISP_URL / MISP_API_KEY not configured in .env. Live threat intelligence lookup unavailable.\n\n"

    # Calculate fraud score strictly from live checks that succeeded.
    # Unconfigured or failed lookups never add false risk penalties.
    fraud_score = 0
    if numverify_status == "ok" and valid_carrier is False:
        fraud_score += 40
    if whatsapp_status == "ok" and not whatsapp_linked:
        fraud_score += 30
    if signal_status == "ok" and signal_linked:
        fraud_score += 25
        
    # Critical threat override if blacklisted in live MISP database
    if misp_status_code == "ok" and misp_flagged:
        fraud_score = 100
        yield "data: [!] Critical override: Threat Index set to 100% due to historical MISP IOC records.\n\n"
        await asyncio.sleep(0.05)
        
    # 5. Splunk SIEM Telemetry Streaming (live only — uses .env unless client_splunk=True handles POST /api/splunk/stream)
    if auto_splunk:
        if client_splunk:
            yield "data: [AUTOMATION] [⏳] Splunk HEC configured in UI — dispatching via secure POST after scan...\n\n"
        else:
            yield "data: [AUTOMATION] [⏳] Streaming telemetry event to Splunk SIEM...\n\n"
            await asyncio.sleep(0.05)
            splunk_url = os.getenv("SPLUNK_HEC_HOST")
            splunk_token = os.getenv("SPLUNK_HEC_TOKEN")
            
            if not splunk_url or not splunk_token:
                yield "data: [AUTOMATION] [𐄂] Splunk HEC failed: Enter your Splunk HEC Host and Token in the UI (or set them in .env).\n\n"
            else:
                try:
                    url = f"{splunk_url.rstrip('/')}/services/collector/event"
                    headers = {
                        "Bypass-Tunnel-Reminder": "true",
                        "Authorization": f"Splunk {splunk_token}",
                    }
                    event_payload = {
                        "event": {
                            "source": "FCSA-OSINT",
                            "sourcetype": "_json",
                            "phone": target,
                            "carrier": carrier,
                            "circle": circle,
                            "fraudScore": min(fraud_score, 100),
                            "whatsapp_linked": whatsapp_linked,
                            "signal_linked": signal_linked,
                            "misp_flagged": misp_flagged
                        }
                    }
                    res = requests.post(url, json=event_payload, headers=headers, timeout=15.0, verify=False)
                    if res.status_code in [200, 201]:
                        yield "data: [AUTOMATION] [✔] Streamed telemetry event to Splunk HEC successfully.\n\n"
                    else:
                        yield f"data: [AUTOMATION] [𐄂] Splunk HEC returned status code {res.status_code}.\n\n"
                except Exception as e:
                    yield f"data: [AUTOMATION] [𐄂] Splunk HEC connection failed: {type(e).__name__}.\n\n"

    # 6. Slack Webhook Notification Outflow (per-user URL or .env default; live only)
    if auto_slack:
        yield "data: [AUTOMATION] [⏳] Triggering Slack notification webhook...\n\n"
        await asyncio.sleep(0.05)
        custom_slack = (slack_webhook or "").strip()
        slack_url = custom_slack or os.getenv("SLACK_WEBHOOK_URL", "").strip()
        
        if not slack_url:
            yield "data: [AUTOMATION] [𐄂] Slack Webhook failed: Enter your Slack Webhook URL in the UI (or set SLACK_WEBHOOK_URL in .env).\n\n"
        elif not is_valid_slack_webhook(slack_url):
            yield "data: [AUTOMATION] [𐄂] Slack Webhook failed: Invalid URL. Must start with https://hooks.slack.com/services/\n\n"
        else:
            try:
                slack_payload = {
                    "text": f"🚨 *FCSA Threat Alert* 🚨\n*Suspect Number*: `{target}`\n*Carrier*: `{carrier}`\n*Region*: `{circle}`\n*Threat Rating*: `{min(fraud_score, 100)}%`\n*WhatsApp*: `{'Active' if whatsapp_linked else whatsapp_status}`\n*Signal*: `{'Active' if signal_linked else signal_status}`\n*MISP Match*: `{'Yes' if misp_flagged else misp_status_code}`"
                }
                res = requests.post(slack_url, json=slack_payload, timeout=8.0)
                if res.status_code == 200 or res.text == "ok":
                    yield "data: [AUTOMATION] [✔] Triggered Slack notification webhook successfully.\n\n"
                else:
                    yield f"data: [AUTOMATION] [𐄂] Slack Webhook returned status code {res.status_code}.\n\n"
            except Exception as e:
                yield f"data: [AUTOMATION] [𐄂] Slack Webhook connection failed: {type(e).__name__}.\n\n"

    yield "data: [+] Telemetry analysis finalized. Target profile updated.\n\n"
    await asyncio.sleep(0.05)

    result_payload = {
        "phone": target,
        "carrier": carrier,
        "circle": circle,
        "fraudScore": min(fraud_score, 100),
        "networkType": "Mobile GSM Link" if valid_carrier is True else ("Invalid Number" if valid_carrier is False else "Unverified"),
        "checks": {
            "numverify": numverify_status,
            "whatsapp": whatsapp_status,
            "signal": signal_status,
            "misp": misp_status_code,
        },
        "social": {
            "whatsapp": {"linked": whatsapp_linked, "status": whatsapp_status, "detail": whatsapp_detail},
            "signal": {"linked": signal_linked, "status": signal_status, "detail": signal_detail}
        },
        "mispFlagged": misp_flagged,
        "mispCasesCount": misp_cases_count,
        "autoSplunkEnabled": auto_splunk,
        "autoSlackEnabled": auto_slack
    }
    
    # SSE Special result prefix
    yield f"data: RESULT:{json.dumps(result_payload)}\n\n"

@app.get("/api/osint/scan-stream")
def scan_stream(
    target: str = Query(..., description="Phone number to scan"),
    auto_splunk: bool = Query(False),
    auto_slack: bool = Query(False),
    slack_webhook: str = Query("", description="Optional per-user Slack Incoming Webhook URL"),
    client_splunk: bool = Query(False, description="True when frontend sends Splunk event via POST /api/splunk/stream")
):
    return StreamingResponse(run_osint_stream(target, auto_splunk, auto_slack, slack_webhook, client_splunk), media_type="text/event-stream")

@app.post("/api/slack/test")
async def test_slack_webhook(payload: dict):
    """Send a live test message to a user-provided Slack Incoming Webhook URL (or .env default)."""
    custom_url = (payload.get("webhook_url") or "").strip()
    slack_url = custom_url or os.getenv("SLACK_WEBHOOK_URL", "").strip()
    if not slack_url:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Enter a Slack Webhook URL first."})
    if not is_valid_slack_webhook(slack_url):
        return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid URL. Must start with https://hooks.slack.com/services/"})
    try:
        res = requests.post(
            slack_url,
            json={"text": "✅ *CrimeTrack Connected* — Live Slack alerts are active for this workspace."},
            timeout=8.0,
        )
        if res.status_code == 200 or res.text == "ok":
            return {"status": "success", "message": "Test alert delivered to Slack!"}
        return JSONResponse(status_code=502, content={"status": "error", "message": f"Slack returned HTTP {res.status_code}."})
    except Exception as e:
        return JSONResponse(status_code=502, content={"status": "error", "message": f"Slack connection failed: {type(e).__name__}"})

# ─────────────────────────────────────────────────────────
#  2. REAL IPDR PCAP EXPORTER (SCAPY PACKET BUILDER)
# ─────────────────────────────────────────────────────────
@app.post("/api/pcap/export")
async def generate_pcap(payload: dict):
    records = payload.get("records", [])
    pkts = []
    
    for r in records:
        src_ip = r.get("src", "192.168.1.102")
        dst_ip = r.get("dst", "8.8.8.8")
        proto = str(r.get("proto", "TCP")).upper()
        port = int(r.get("port", 443))
        
        ip_pkt = IP(src=src_ip, dst=dst_ip)
        if proto == "TCP":
            pkt = ip_pkt/TCP(sport=12345, dport=port, flags="S")
        elif proto == "UDP":
            pkt = ip_pkt/UDP(sport=12345, dport=port)
        elif proto == "ICMP":
            pkt = ip_pkt/ICMP()
        else:
            pkt = ip_pkt
        pkts.append(pkt)
        
    # Write Scapy binary PCAP file
    temp_dir = tempfile.gettempdir()
    pcap_path = os.path.join(temp_dir, f"network_trace_{int(asyncio.get_event_loop().time())}.pcap")
    
    if pkts:
        wrpcap(pcap_path, pkts)
    else:
        # generate a single dummy packet to avoid empty file error
        wrpcap(pcap_path, [IP(src="192.168.1.102", dst="8.8.8.8")/TCP(sport=12345, dport=80)])
        
    return FileResponse(pcap_path, media_type="application/octet-stream", filename="network_audit_trace.pcap")

# ─────────────────────────────────────────────────────────
#  3. LIVE SPLUNK SIEM STREAM HEC PROXY
# ─────────────────────────────────────────────────────────
@app.post("/api/splunk/test")
async def test_splunk_hec(payload: dict):
    """Send a live test event to a user-provided Splunk HEC endpoint (or .env default)."""
    custom_host = (payload.get("host") or "").strip()
    token = (payload.get("token") or "").strip() or os.getenv("SPLUNK_HEC_TOKEN", "").strip()
    splunk_host = custom_host or os.getenv("SPLUNK_HEC_HOST", "").strip()

    if not splunk_host or not token:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Enter both Splunk HEC Host and Token."})
    if custom_host and not is_valid_public_splunk_host(custom_host):
        return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid Splunk host URL. Must be a public http(s) endpoint."})

    try:
        url = f"{splunk_host.rstrip('/')}/services/collector/event"
        res = requests.post(
            url,
            json={"event": {"source": "FCSA-OSINT", "sourcetype": "_json", "message": "CrimeTrack Splunk HEC connection test"}},
            headers={"Authorization": f"Splunk {token}"},
            timeout=10.0,
            verify=bool(not custom_host and os.getenv("SPLUNK_VERIFY_SSL", "false").lower() == "true") if not custom_host else True,
        )
        if res.status_code in (200, 201):
            return {"status": "success", "message": "Test event delivered to Splunk HEC!"}
        return JSONResponse(status_code=502, content={"status": "error", "message": f"Splunk HEC returned HTTP {res.status_code}."})
    except Exception as e:
        return JSONResponse(status_code=502, content={"status": "error", "message": f"Splunk connection failed: {type(e).__name__}"})

@app.post("/api/splunk/stream")
async def stream_to_splunk(payload: dict):
    custom_host = (payload.get("host") or "").strip()
    token = (payload.get("token") or "").strip() or os.getenv("SPLUNK_HEC_TOKEN", "").strip()
    records = payload.get("records", [])
    splunk_host = custom_host or os.getenv("SPLUNK_HEC_HOST", "").strip()

    if not splunk_host or not token:
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "success_count": 0,
                "message": "Splunk HEC is not configured. Enter Host and Token in the UI or set SPLUNK_HEC_HOST and SPLUNK_HEC_TOKEN in .env.",
            },
        )
    if custom_host and not is_valid_public_splunk_host(custom_host):
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "success_count": 0,
                "message": "Invalid Splunk host URL. Must be a public http(s) endpoint.",
            },
        )
    verify_ssl = True if custom_host else (os.getenv("SPLUNK_VERIFY_SSL", "false").lower() == "true")
    
    url = f"{splunk_host.rstrip('/')}/services/collector/event"
    headers = {"Authorization": f"Splunk {token}"}
    
    success_count = 0
    errors = []
    
    for r in records:
        event_data = {
            "time": r.get("time"),
            "event": {
                "source": r.get("src"),
                "destination": r.get("dst"),
                "protocol": r.get("proto"),
                "port": r.get("port"),
                "service": r.get("svc"),
                "threat_level": r.get("threat"),
                "description": r.get("desc", "IPDR Log Entry")
            }
        }
        try:
            res = requests.post(url, json=event_data, headers=headers, timeout=5.0, verify=verify_ssl)
            if res.status_code == 200:
                success_count += 1
            else:
                errors.append(f"Splunk HEC code {res.status_code}: {res.text}")
        except Exception as e:
            errors.append(str(e))
            
    if errors:
        return {
            "status": "partial_success" if success_count else "error",
            "success_count": success_count,
            "message": "Connection to Splunk HEC failed or was refused. Is Splunk active on port 8088?",
            "errors": errors[:3]
        }
        
    return {"status": "success", "success_count": success_count, "message": "Telemetry streamed successfully to Splunk."}

# ─────────────────────────────────────────────────────────
#  4. LIVE MISP THREAT INTEL SYNC
# ─────────────────────────────────────────────────────────
@app.post("/api/misp/export")
async def export_to_misp(payload: dict):
    custom_url = (payload.get("url") or "").strip()
    custom_key = (payload.get("api_key") or "").strip()
    misp_url = custom_url or os.getenv("MISP_URL", "").strip()
    misp_key = custom_key or os.getenv("MISP_API_KEY", "").strip()
    stix_payload = payload.get("stix")
    
    if not misp_url or not misp_key:
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "message": "MISP is not configured. Enter MISP URL and API Key in the UI or set MISP_URL and MISP_API_KEY in .env."
            },
        )
    if custom_url and not is_valid_public_splunk_host(custom_url):
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "message": "Invalid MISP URL. Must be a public http(s) endpoint."
            },
        )
    verify_ssl = True if custom_url else (os.getenv("MISP_VERIFY_SSL", "false").lower() == "true")
        
    try:
        from pymisp import ExpandedPyMISP, MISPEvent
        misp = ExpandedPyMISP(misp_url, misp_key, ssl=verify_ssl, debug=False, timeout=15.0)
        misp.requests_session.headers.update({"Bypass-Tunnel-Reminder": "true"})
        
        event = MISPEvent()
        event.info = f"FCSA Flagged Suspect: {payload.get('phone', 'Unknown target')}"
        event.threat_level_id = 3
        event.distribution = 0
        
        event.add_attribute('phone-number', payload.get('phone'), comment='SIM flagged as suspect bank alert aggregator')
        
        stix_str = json.dumps(stix_payload, indent=2)
        event.add_attribute('attachment', stix_str, comment='STIX 2.1 Threat Indicator Observable bundle', filename=f"stix_observable_{payload.get('phone')}.json")
        
        misp_event = misp.add_event(event)
        
        event_id = getattr(misp_event, 'id', None)
        if event_id is None and isinstance(misp_event, dict):
            event_id = misp_event.get('id')
        if event_id is None:
            event_id = 'Created'
            
        return {
            "status": "success", 
            "message": f"Successfully published threat observable to MISP Server: Event ID {event_id}"
        }
    except Exception as e:
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "message": f"Failed to publish observable to live MISP server: {type(e).__name__}"
            },
        )

@app.post("/api/misp/test")
def test_misp_connection(payload: dict):
    """Verify connectivity and auth against a user-provided MISP URL + API key (or .env default)."""
    custom_url = (payload.get("url") or "").strip()
    custom_key = (payload.get("api_key") or "").strip()
    misp_url = custom_url or os.getenv("MISP_URL", "").strip()
    misp_key = custom_key or os.getenv("MISP_API_KEY", "").strip()

    if not misp_url or not misp_key:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Enter both MISP URL and API Key."})
    if custom_url and not is_valid_public_splunk_host(custom_url):
        return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid MISP URL. Must be a public http(s) endpoint."})
    verify_ssl = True if custom_url else (os.getenv("MISP_VERIFY_SSL", "false").lower() == "true")

    try:
        url = f"{misp_url.rstrip('/')}/servers/getPyMISPVersion.json"
        headers = {"Authorization": misp_key, "Accept": "application/json", "Bypass-Tunnel-Reminder": "true"}
        res = requests.get(url, headers=headers, verify=verify_ssl, timeout=8.0)
        if res.status_code == 200:
            data = res.json()
            version = data.get("version", "2.4.x")
            return {"status": "online", "version": version, "message": f"Connected to MISP v{version}!"}
        return JSONResponse(status_code=502, content={"status": "error", "message": f"MISP returned HTTP {res.status_code}."})
    except Exception as e:
        return JSONResponse(status_code=502, content={"status": "error", "message": f"MISP connection failed: {type(e).__name__}"})

@app.get("/api/misp/status")
def misp_status():
    misp_url = os.getenv("MISP_URL")
    misp_key = os.getenv("MISP_API_KEY")
    if not misp_url or not misp_key:
        missing = [k for k in ("MISP_URL", "MISP_API_KEY") if not os.getenv(k)]
        return {"status": "configured_error", "message": f"Missing {', '.join(missing)} in .env", "url": misp_url or ""}
    try:
        # Perform a raw fast HTTP request instead of the heavy PyMISP client handshake
        url = f"{misp_url.rstrip('/')}/servers/getPyMISPVersion.json"
        headers = {"Authorization": misp_key, "Accept": "application/json", "Bypass-Tunnel-Reminder": "true"}
        res = requests.get(url, headers=headers, verify=False, timeout=2.5)
        if res.status_code == 200:
            data = res.json()
            version = data.get("version", "2.4.x")
            return {"status": "online", "version": version, "url": misp_url}
        else:
            return {"status": "offline", "message": f"MISP API returned HTTP {res.status_code}", "url": misp_url}
    except Exception as e:
        return {"status": "offline", "message": str(e), "url": misp_url}

@app.get("/api/wassenger/status")
def check_wassenger_status():
    if not WASSENGER_API_KEY:
        return {"status": "missing", "message": "WASSENGER_API_KEY is missing from .env"}
    try:
        url = "https://api.wassenger.com/v1/devices"
        res = wassenger_request("GET", url)
        if res.status_code == 200:
            devices = res.json()
            if isinstance(devices, list) and len(devices) > 0:
                online_devices = [
                    d for d in devices 
                    if d.get("status") == "operative" and d.get("session", {}).get("status") == "online"
                ]
                if online_devices:
                    device_names = ", ".join([d.get("phone", d.get("name", "Unknown")) for d in online_devices])
                    return {"status": "active", "message": f"Connected to device: {device_names}"}
                else:
                    return {"status": "offline", "message": "Key valid, but device is currently OFFLINE."}
            else:
                return {"status": "empty", "message": "Key valid, but NO devices linked to this key's workspace."}
        elif res.status_code == 401:
            return {"status": "expired", "message": "API Key is expired or invalid."}
        else:
            return {"status": "error", "message": f"API returned status code {res.status_code}."}
    except Exception as e:
        return {"status": "error", "message": f"Failed to reach Wassenger API: {type(e).__name__}"}

@app.get("/api/signal/status")
def check_signal_status():
    missing = [k for k in ("SIGNAL_API_URL", "SIGNAL_NUMBER") if not os.getenv(k)]
    if missing:
        return {"status": "missing", "message": f"Missing {', '.join(missing)} in .env"}
    try:
        about_url = f"{SIGNAL_API_URL.rstrip('/')}/v1/about"
        res = requests.get(about_url, timeout=8.0)
        if res.status_code != 200:
            return {"status": "error", "message": f"Signal API returned HTTP {res.status_code}"}
        accounts_res = requests.get(f"{SIGNAL_API_URL.rstrip('/')}/v1/accounts", timeout=8.0)
        if accounts_res.status_code == 200:
            accounts = accounts_res.json()
            sender = SIGNAL_NUMBER.strip()
            if not sender.startswith("+"):
                sender = f"+{sender}"
            if isinstance(accounts, list) and sender in accounts:
                return {"status": "active", "message": "Signal gateway online and account linked."}
            return {"status": "unlinked", "message": "Gateway online, but SIGNAL_NUMBER is not linked yet."}
        return {"status": "online", "message": "Signal gateway reachable."}
    except Exception as e:
        return {"status": "error", "message": f"Failed to reach Signal API: {type(e).__name__}"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
