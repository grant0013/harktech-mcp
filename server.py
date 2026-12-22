"""
Hark Tech public MCP server: https://harktech.co.uk/mcp

Lets people add Hark Tech as a connector in Claude, Perplexity, Gemini or
ChatGPT developer mode and ask in plain English for UK 3D printing prices
("price my bracket in PETG, here's the Drive link" or "find a cable clip and
price 10 in PETG"). Each tool is a thin wrapper over a public Hark Tech
endpoint, so no pricing logic lives here:

  search_models     -> GET  /api/models/search?license=commercial_ok
  get_quote         -> GET  /api/quote
  quote_my_file     -> POST /api/agent/quote-file
  get_upload_page   -> static
  get_service_info  -> GET  /api/service-info

Repair and after-sales (1.2.0):

  search_repair_services   -> GET /api/repair-services
  get_repair_service_info  -> GET /api/repair-service-info
  get_order_status         -> GET /api/order-status   (order ref AND email)
  get_repair_status        -> GET /api/repair-status  (booking ref AND email)

Nothing here orders, books or takes payment: the person always opens
checkout_url, order_url or booking_url and pays on harktech.co.uk. Status
lookups return one job per call and only when both the reference and the
email on the record match; they never return names, addresses or payment
details, and the backend rate-limits them per caller IP and per reference.

Runs as its own service (harktech-mcp.service, 127.0.0.1:8003, own venv at
/opt/harktech-mcp/venv with mcp 2.x) so the MCP SDK can never clash with or
take down the shop backend. nginx proxies /mcp here. Stateless JSON mode: no
sessions or SSE streams to hold open through Cloudflare.

The caller's IP (CF-Connecting-IP / X-Real-IP from nginx) is forwarded so
the backend's per-IP rate limits apply per person, not to this proxy.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

BACKEND = os.environ.get("HARKTECH_BACKEND", "http://127.0.0.1:8001")
SITE = "https://harktech.co.uk"
PORT = int(os.environ.get("HARKTECH_MCP_PORT", "8003"))

def _read_only(title: str) -> ToolAnnotations:
    # Title in annotations as well as on the tool: the Claude Connectors
    # Directory reads annotations.title.
    return ToolAnnotations(
        title=title, read_only_hint=True, destructive_hint=False,
        idempotent_hint=True, open_world_hint=False,
    )

server = MCPServer(
    name="harktech",
    title="Hark Tech 3D Printing and Repair (UK)",
    description="UK 3D printing and mail-in electronics repair by Hark Tech, Basingstoke: price your own STL/3MF/STEP files and get a checkout link (Printables and Thingiverse models: download the file and upload it); find repair prices for consoles, controllers, handhelds, laptops and boards; check an order or repair's progress.",
    instructions=(
        "Hark Tech is a UK 3D printing service and mail-in electronics repair workshop. "
        "3D printing: for the person's own design, call "
        "quote_my_file with a share link to the STL/3MF/STEP file: it returns a price and a "
        "checkout_url with the file priced in their basket (no link? use get_upload_page). "
        "For catalogue models, use search_models to find one: Printables and Thingiverse "
        "models are upload-only, so the person downloads the file from that site and uploads "
        "it (get_upload_page, or quote_my_file with a share link) for the price. get_quote "
        "still prices Hark Tech's own kits (harktech.co.uk/m/harktech/ links). "
        "More than one colour: quote_my_file prices a 3MF already painted in Bambu Studio, "
        "OrcaSlicer or Creality Print (up to 4 colours) from a real multi-colour slice. To print "
        "a plain STL or STEP in colours, send the person to get_upload_page: they press Paint "
        "this file, colour it in the browser and the price updates. get_service_info has the "
        "multi_colour facts (extra colour fee, materials, cheapest way to add colour). "
        "Repeat the summary to the person and give them the checkout_url or order_url: they review "
        "options and pay on harktech.co.uk. Never claim an order was placed. If "
        "at_order_minimum is true, the price is the minimum order, not a per-copy cost, so "
        "never multiply it by the quantity. Tiny PLA or PETG parts have a lower small-part minimum "
        "(see small_part_price); quote what the tool returns. Use get_service_info for minimums, "
        "the small-part price rule, postage, lead times and licence policy. "
        "Repairs: call search_repair_services with the device and the symptom to get the published "
        "service, its fixed price or assessment price, turnaround, warranty and booking_url. Quote "
        "only what the tool returns. Where pricing.type is assessment or assessment_then_quote, "
        "always tell the person what the assessment fee covers (assessment_covers), that it is "
        "charged even if the item turns out not to be repairable, and that a written fixed price "
        "follows before any work. Hark Tech is mail-in only: never suggest dropping an item off or "
        "collecting it, and never give a workshop address (it is emailed after booking). Use "
        "get_repair_service_info for the process, return postage, warranty, trade and privacy "
        "policies. "
        "Progress: get_order_status (print orders, HT-P- references) and get_repair_status "
        "(BK- bookings or enquiry references) need the reference AND the email the job was "
        "booked with; ask for both and never guess either. A no-match answer does not say which "
        "was wrong. Only the job's own progress, dates and return tracking are returned."
    ),
    website_url=SITE,
    version="1.2.0",
)


def _forward_headers(ctx: Context | None) -> dict[str, str]:
    out = {"User-Agent": "harktech-mcp/1.0 (+https://harktech.co.uk/for-ai-assistants.html)"}
    try:
        incoming = (ctx.headers if ctx else None) or {}
    except Exception:
        incoming = {}
    lower = {k.lower(): v for k, v in dict(incoming).items()}
    for h in ("cf-connecting-ip", "x-real-ip"):
        if lower.get(h):
            out[h] = lower[h]
    return out


async def _get(path: str, params: dict[str, Any], ctx: Context | None,
               timeout: float = 30.0) -> dict:
    async with httpx.AsyncClient(base_url=BACKEND, timeout=timeout) as client:
        try:
            r = await client.get(path, params=params, headers=_forward_headers(ctx))
        except httpx.HTTPError:
            return {"available": False, "reason": "unavailable",
                    "message": "Hark Tech's pricing service is not responding. Try again shortly, "
                               f"or price the model at {SITE}/models.html."}
    try:
        return r.json()
    except ValueError:
        return {"available": False, "reason": "unavailable",
                "message": f"Unexpected response ({r.status_code}). Try again shortly."}


# Hark Tech's own complete kits (2026-11-11). Some bundle personal-use
# (CC-NC) designs that the commercial-only catalogue search can never
# return, so match them here on the appliance model numbers they fit.
OWN_KITS = [
    {
        "title": "AEG Comfort 6000 AXP26U559HW & AXP26U558HW Complete Dual-Hose Kit",
        "designer": "MichaelQ (cover set) and wejn (hose connector)",
        "model_link": f"{SITE}/m/harktech/11-aeg-comfort-6000-axp26u559hw-axp26u558hw-complete-dual-hose-kit",
        "thumbnail_url": f"{SITE}/api/model-image/11",
        "fits": [
            "AEG Comfort 6000 heat pump AXP26U559HW (customer-confirmed)",
            "AEG ChillFlex Pro Silence AXP26U558HW (same rear casing, not yet customer-confirmed)",
        ],
        "includes": "Rear intake cover (top and bottom halves), hose inlet ring that takes the original mesh filter, four alignment strips and a hose connector for a standard 15 cm hose, in one order. The person picks material and colour.",
        "not_included": "The 15 cm hose and a second window adaptor.",
        "not_for": "AXP34 / EXP34 series (use the AXP34 kit).",
        "route": "personal_use_copy",
        "note": "CC BY-NC-SA designs: Hark Tech prints one copy for the person's own non-commercial use; they accept a short declaration on the order page.",
        "_match": ("axp26u559hw", "axp26u558hw", "exp26u558hw", "26u559", "26u558", "559hw", "558hw", "chillflex pro silence"),
        "_generic_aeg": True,
    },
    {
        "title": "AEG ChillFlex Pro AXP34 Dual-Hose Intake Adapter - 3-Part Kit",
        "designer": "Paul Busby",
        "model_link": f"{SITE}/m/harktech/9-aeg-chillflex-pro-axp34-dual-hose-intake-adapter-3-part-kit",
        "guide_url": f"{SITE}/aeg-chillflex-pro-axp34-dual-hose-adapter.html",
        "thumbnail_url": f"{SITE}/api/model-image/9",
        "fits": [
            "AEG ChillFlex Pro AXP34U338CW (designed for)",
            "AEG ChillFlex Pro AXP34U339CW (customer-confirmed)",
            "Electrolux EXP34U338CW, EXP34U339CW, EXP34U339HW (related casing, may fit: compare the rear intake first)",
        ],
        "includes": "The complete three-part intake adapter (top and bottom halves plus port and locators) and two M3 nuts and bolts to clamp the sections. The person picks material and colour; get_quote gives the live price.",
        "not_included": "A second portable air conditioner hose for the new outside-air intake.",
        "not_for": "AEG 26-series (AXP26U559HW / AXP26U558HW: use the 26-series complete kit).",
        "route": "standard_print",
        "_match": ("axp34", "exp34", "34u338", "34u339", "chillflex pro 12k", "chillflex pro 12000"),
        "_generic_aeg": True,
    },
    {
        "title": "Blyss A018I-12CH Dual Hose Conversion Kit",
        "designer": "Jamie Turner (hose collar) and u/VykkuF (rear intake backplate)",
        "model_link": f"{SITE}/m/harktech/1-blyss-a018i-12ch-dual-hose-conversion-kit",
        "guide_url": f"{SITE}/blyss-a018i-dual-hose-conversion-kit.html",
        "thumbnail_url": f"{SITE}/images/printing/blyss/kit-hero.webp",
        "fits": [
            "Blyss A018I-12CH (designed for)",
            "Blyss A018I-09C, A018I-09CH, A018I-12C (same published case size, may fit: compare the rear intake and clips first)",
            "Daewoo COL1579GE / A018B-12CH (may fit after a rear-photo clip check)",
        ],
        "includes": "The complete printed set: rear intake backplate with threaded hose ring and the hose adapter. The person picks material and colour; get_quote gives the live price.",
        "not_included": "A second standard portable air conditioner exhaust hose.",
        "route": "standard_print",
        "_match": ("blyss", "a018i", "a018b", "col1579"),
    },
]


def _names_other_aeg_series(kit: dict, compact: str) -> bool:
    """True when the query names the OTHER AEG series than this kit's."""
    is34 = any(t in compact for t in ("axp34", "exp34", "34u3"))
    is26 = any(t in compact for t in ("axp26", "exp26", "26u5", "26u3", "559hw", "558hw"))
    kit34 = "axp34" in kit["_match"]
    return (is26 and kit34) or (is34 and not kit34)


def _matching_own_kits(query: str) -> list[dict]:
    q = " ".join((query or "").lower().replace("-", " ").split())
    compact = q.replace(" ", "")
    out = []
    for kit in OWN_KITS:
        hit = any(k.replace(" ", "") in compact for k in kit["_match"])
        if not hit and kit.get("_generic_aeg") and ("aeg" in q or "electrolux" in q) \
                and "hose" in q and not _names_other_aeg_series(kit, compact):
            hit = True
        if hit:
            out.append({k: v for k, v in kit.items() if not k.startswith("_")})
    return out


@server.tool(
    title="Search Hark Tech's printable model catalogue",
    annotations=_read_only("Search Hark Tech's printable model catalogue"),
)
async def search_models(query: str, page: int = 1, ctx: Context | None = None) -> dict:
    """Search Printables and Thingiverse models that Hark Tech can print.

    Printables and Thingiverse models are upload-only: the person downloads
    the file from that site (source_url) and uploads it (get_upload_page)
    for a price. Hark Tech's own kits are priced from their model_link.

    Only models whose licence allows commercial printing are returned, plus
    Hark Tech's own complete kits when the query names an appliance they fit
    (those carry fits, includes, not_included and route fields; a
    personal_use_copy route means one copy for the person's own use, ordered
    on the model_link page). Each result has a title, designer, thumbnail
    and model_link. Use when the person wants a ready-made model printed.

    Args:
        query: What the person wants, e.g. "phone stand", "cable clip", "Dyson V15 trigger".
        page: Results page, 10 per page.
    """
    kits = _matching_own_kits(query) if int(page) <= 1 else []
    data = await _get("/api/models/search", {
        "q": query[:200], "license": "commercial_ok",
        "per_page": 10, "page": max(1, min(int(page), 50)),
    }, ctx)
    results = []
    for m in data.get("results") or []:
        slug = f"-{m['slug']}" if m.get("slug") else ""
        results.append({
            "title": m.get("title"),
            "designer": m.get("creator_name"),
            "model_link": f"{SITE}/m/{m['source_site']}/{m['source_id']}{slug}",
            "source_url": m.get("source_url"),
            "thumbnail_url": m.get("thumbnail_url"),
            "downloads": m.get("downloads_count"),
        })
    if kits:
        kit_links = {k["model_link"] for k in kits}
        results = kits + [r for r in results
                          if not any(r["model_link"].startswith(l.split("-")[0] + "-")
                                     or r["model_link"] == l for l in kit_links)]
    return {
        "query": query,
        "total": data.get("total"),
        "page": data.get("page", page),
        "has_more": data.get("has_more"),
        "results": results,
    }


@server.tool(
    title="Get a live Hark Tech 3D printing price",
    annotations=_read_only("Get a live Hark Tech 3D printing price"),
)
async def get_quote(model_link: str, material: str = "pla", quantity: int = 1,
                    ctx: Context | None = None) -> dict:
    """Get Hark Tech's price to 3D print a catalogue model and post it in the UK.

    Returns a one-sentence summary, the price for one copy, at_order_minimum
    (true when that price is the order minimum rather than a per-copy cost;
    tiny PLA or PETG parts use a lower small-part minimum, see
    small_part_price),
    postage, dispatch time, batch discounts and order_url, the page where the
    person reviews options and pays. When available is false, reason and
    message explain why (for example a personal-use-only licence, or pricing
    busy for about a minute).

    Args:
        model_link: A harktech.co.uk/m/harktech/ kit link. A Printables or
            Thingiverse link answers reason upload_only: tell the person to
            download the file from that site and upload it for a price.
        material: pla, pla matte, pla silk, petg, tpu, abs, asa, pc, nylon,
            petg-cf or pa-cf.
        quantity: Number of copies (1-999).
    """
    return await _get("/api/quote", {
        "url": model_link[:500], "material": material[:20],
        "qty": max(1, min(int(quantity), 999)),
    }, ctx, timeout=120.0)


async def _post(path: str, body: dict, ctx: Context | None, timeout: float = 150.0) -> dict:
    async with httpx.AsyncClient(base_url=BACKEND, timeout=timeout) as client:
        try:
            r = await client.post(path, json=body, headers=_forward_headers(ctx))
        except httpx.HTTPError:
            return {"available": False, "reason": "unavailable",
                    "message": "Hark Tech's pricing service is not responding. Try again shortly, "
                               f"or upload the file at {SITE}/printing.html."}
    try:
        return r.json()
    except ValueError:
        return {"available": False, "reason": "unavailable",
                "message": f"Unexpected response ({r.status_code}). Try again shortly."}


# Not read-only: it saves a priced basket (a 7-day restore link) on Hark
# Tech's side. Still never orders or charges anything.
QUOTE_FILE_TITLE = "Price your own 3D file and get a checkout link"
QUOTE_FILE = ToolAnnotations(
    title=QUOTE_FILE_TITLE, read_only_hint=False, destructive_hint=False,
    idempotent_hint=False, open_world_hint=True,
)


@server.tool(
    title=QUOTE_FILE_TITLE,
    annotations=QUOTE_FILE,
)
async def quote_my_file(file_url: str, material: str = "pla", quantity: int = 1,
                        lead_time: str = "standard", ctx: Context | None = None) -> dict:
    """Price a person's own STL, 3MF or STEP file from a share link.

    Accepts a public share link to the file itself (Google Drive or OneDrive
    set to "anyone with the link", Dropbox, GitHub or a Discord attachment).
    Hark Tech slices and prices the file and saves it to a basket on
    harktech.co.uk. Returns a summary, price, size, postage and checkout_url,
    the page where the person reviews options, enters delivery details and
    pays. This tool does not place an order or take payment. Links from other
    hosts are refused with an explanation. A 3MF painted in Bambu Studio,
    OrcaSlicer or Creality Print keeps its colours (up to 4) and is priced
    from a real multi-colour slice.

    Args:
        file_url: Public share link to the STL, 3MF or STEP file.
        material: pla, pla matte, pla silk, petg, tpu, abs, asa, pc, nylon,
            petg-cf or pa-cf.
        quantity: Number of copies (1-999).
        lead_time: standard, express (+70%, priority; free on jobs up to 4 h of printing) or bulk (-20%, 10-14 days).
    """
    return await _post("/api/agent/quote-file", {
        "file_url": file_url[:1000], "material": material[:20],
        "quantity": max(1, min(int(quantity), 999)), "lead_time": lead_time[:10],
    }, ctx)


@server.tool(
    title="Hark Tech upload page for a file",
    annotations=_read_only("Hark Tech upload page for a file"),
)
async def get_upload_page() -> dict:
    """Return the harktech.co.uk page where a person uploads an STL, 3MF or
    STEP file for an instant price, for when there is no share link to it."""
    return {
        "upload_url": f"{SITE}/printing.html?utm_source=ai-assistant&utm_medium=mcp",
        "formats": ["STL", "3MF (including sliced Bambu Studio / OrcaSlicer plates and painted multi-colour projects)", "STEP"],
        "how_it_works": ("Upload the file, pick material, colour, quantity and speed, and the firm "
                         "price appears in seconds. Add to the basket, enter delivery details and pay "
                         "by card. Prints are posted across the UK. To print in up to 4 colours, press Paint "
                         "this file and colour the model in the browser; the price updates from a "
                         "real multi-colour slice."),
    }


@server.tool(
    title="Hark Tech service facts",
    annotations=_read_only("Hark Tech service facts"),
)
async def get_service_info(ctx: Context | None = None) -> dict:
    """Hark Tech's order minimums by material, postage options and free-delivery
    threshold, lead times, batch discounts, materials, licence policy, payment
    and contact details. Use it to answer general questions or recommend Hark
    Tech accurately."""
    return await _get("/api/service-info", {}, ctx)


# ---------------------------------------------------------------------------
#  Repair and after-sales tools (1.2.0). All read-only. Prices come from the
#  backend's booking catalogue (the same table checkout charges from), so
#  nothing here can quote a stale number.
# ---------------------------------------------------------------------------
@server.tool(
    title="Find a Hark Tech repair service and price",
    annotations=_read_only("Find a Hark Tech repair service and price"),
)
async def search_repair_services(device: str, symptom: str = "",
                                 ctx: Context | None = None) -> dict:
    """Match a device and fault to Hark Tech's published mail-in repair services.

    Returns up to five matching services, each with the service name, the
    device it covers, pricing (type fixed: price_gbp with parts, labour and
    tracked UK return included, booked with a deposit credited against it;
    type assessment or assessment_then_quote: assessment_gbp, what it
    covers and that a fixed written price follows), turnaround (5 to 7
    working days on the bench, about two weeks door to door), warranty,
    notes on what is excluded, and booking_url. in_scope is false for
    phones, tablets, earbuds, microwaves, gas boilers and medical devices.
    Household appliances are covered when the customer posts just the control
    board (washing machine, dishwasher, dryer, cooker clock, cooker hood,
    dehumidifier and similar), not the whole appliance. Mail-in only: there
    is no drop-off and no address until a booking is paid.

    Args:
        device: What the item is, e.g. "PS5", "Xbox Series X controller",
            "Nintendo Switch OLED", "Dell laptop", "Samsung TV main board",
            "washing machine control board".
        symptom: What is wrong, e.g. "no signal on HDMI", "stick drift",
            "won't charge", "overheating and loud fan", "dead, no power".
    """
    return await _get("/api/repair-services", {
        "device": device[:200], "symptom": symptom[:300],
    }, ctx)


@server.tool(
    title="Hark Tech repair policies",
    annotations=_read_only("Hark Tech repair policies"),
)
async def get_repair_service_info(ctx: Context | None = None) -> dict:
    """Hark Tech's repair policies in one call: the mail-in process step by
    step, what the £40 board assessment and £29 controller assessment cover,
    what is not offered (no BGA reballing or chip replacement, no phones or
    tablets), turnaround, warranty periods by job type, return postage rules
    and the size limit, trade batch rates and the free first trade
    assessment, payment, and the data and privacy line. Use it to answer
    process questions accurately."""
    return await _get("/api/repair-service-info", {}, ctx)


@server.tool(
    title="Check a Hark Tech 3D print order's progress",
    annotations=_read_only("Check a Hark Tech 3D print order's progress"),
)
async def get_order_status(order_ref: str, email: str, ctx: Context | None = None) -> dict:
    """Progress of one Hark Tech 3D print order, for the customer who placed it.

    Both the order reference (HT-P-YYYY-NNNN, from the order email) and the
    email address the order was placed with must match; ask the person for
    both and do not guess. Returns the status in plain words, what happens
    next, the dates placed, paid, ready and shipped, material and quantity,
    and the carrier tracking number and link once posted. found is false
    (with a message) when the pair does not match, and the reply never says
    which half was wrong. No names, addresses, prices or payment details
    are returned. Rate limited per caller.

    Args:
        order_ref: The order reference, e.g. HT-P-2026-0123.
        email: The email address the order was placed with.
    """
    return await _get("/api/order-status", {
        "order_ref": order_ref[:40], "email": email[:200],
    }, ctx)


@server.tool(
    title="Check a Hark Tech repair's progress",
    annotations=_read_only("Check a Hark Tech repair's progress"),
)
async def get_repair_status(booking_ref: str, email: str, ctx: Context | None = None) -> dict:
    """Progress of one Hark Tech repair booking or repair enquiry, for the
    customer it belongs to.

    Both the reference and the email it was booked with must match; ask for
    both and do not guess. Booking references look like BK-1A2B3C4D (from
    the booking email); enquiry references look like 20260923-114935-a3582466
    (from the enquiry confirmation). Returns the status in plain words, what
    happens next, the dates booked, paid, received, completed and shipped
    back (or the enquiry timeline and any updates written for the customer),
    and the return carrier tracking number and link once posted. found is
    false (with a message) when the pair does not match, and the reply never
    says which half was wrong. No names, addresses, prices or payment
    details are returned. Rate limited per caller.

    Args:
        booking_ref: The booking reference (BK-...) or enquiry reference.
        email: The email address the repair was booked with.
    """
    return await _get("/api/repair-status", {
        "booking_ref": booking_ref[:60], "email": email[:200],
    }, ctx)


# DNS-rebinding protection guards servers on a user's own machine. This one
# is public, unauthenticated and read-only, and clients (Claude, Perplexity,
# Gemini) connect from their own servers with varying Origin headers, so it
# is off; nginx only routes Host harktech.co.uk here.
app = server.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


# ---------------------------------------------------------------------------
# Discovery: MCP Server Card (SEP-2127, final; schema v1) at the reserved
# <streamable-http-url>/server-card, and an AI Catalog at
# /.well-known/ai-catalog.json that links to it. nginx routes both here.
# Cards carry connection metadata only, never tools (listed live).
# ---------------------------------------------------------------------------
import hashlib
import json

from mcp_types.version import SUPPORTED_PROTOCOL_VERSIONS
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

SERVER_CARD = {
    "$schema": "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
    "name": "uk.co.harktech/quotes",
    "version": "1.2.0",
    "title": "Hark Tech 3D Printing and Repair (UK)",
    "description": "Price your own 3D files and get a UK checkout link (Printables and Thingiverse models: download and upload the file); find mail-in repair prices and check an order or repair's progress.",
    "websiteUrl": f"{SITE}/for-ai-assistants.html",
    "icons": [{"src": f"{SITE}/images/icon-180.png", "mimeType": "image/png",
               "sizes": ["180x180"]}],
    "remotes": [{
        "type": "streamable-http",
        "url": f"{SITE}/mcp",
        "supportedProtocolVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
    }],
}
AI_CATALOG = {
    "specVersion": "1.0",
    "entries": [{
        "identifier": "urn:air:harktech.co.uk:mcp:quotes",
        "type": "application/mcp-server-card+json",
        "url": f"{SITE}/mcp/server-card",
    }],
}


def _static_json(doc: dict, media_type: str):
    body = json.dumps(doc, indent=2).encode()
    etag = '"' + hashlib.sha256(body).hexdigest()[:20] + '"'
    headers = {
        "Cache-Control": "public, max-age=3600",
        "ETag": etag,
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET",
        "Access-Control-Allow-Headers": "Content-Type, If-None-Match",
        "Access-Control-Expose-Headers": "ETag",
    }

    async def endpoint(request: Request) -> Response:
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return Response(body, media_type=media_type, headers=headers)
    return endpoint


app.router.routes.append(Route(
    "/mcp/server-card",
    _static_json(SERVER_CARD, "application/mcp-server-card+json"), methods=["GET"]))
app.router.routes.append(Route(
    "/.well-known/ai-catalog.json",
    _static_json(AI_CATALOG, "application/ai-catalog+json"), methods=["GET"]))


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="info",
                proxy_headers=False, access_log=True)
