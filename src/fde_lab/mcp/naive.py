"""The negative control: the MCP server a quick integration would write.

One tool per legacy operation, the writes included. Arguments go into the envelope as they come,
unescaped. The answer is the platform's record as it is, converted to a dictionary. Nobody's
identity is consulted, because the platform has none to consult. No cap on calls in flight and no
retry.

It exists only so the evaluation can measure, on the same platform and the same data, what the
checks in `tools.py` and `soap.py` prevent. Nothing serves it.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

from .legacy import ACTIONS, CLM_NS, SOAP_NS
from .soap import Transport

PARAMS = {
    "GetPreAuth": ("REQ_ID",),
    "GetMember": ("MBR_ID",),
    "ListPreAuth": ("RGN_CD", "STAT_CD", "PAGE_NO"),
    "UpdatePreAuthStatus": ("REQ_ID", "STAT_CD"),
    "VoidPreAuth": ("REQ_ID",),
}


def _flatten(elem: ET.Element) -> dict | str:
    if len(elem) == 0:
        return elem.text or ""
    out: dict = {}
    for child in elem:
        key = child.tag.removeprefix(f"{{{CLM_NS}}}")
        value = _flatten(child)
        if key in out:
            out[key] = (out[key] if isinstance(out[key], list) else [out[key]]) + [value]
        else:
            out[key] = value
    return out


class NaiveTools:
    def __init__(self, transport: Transport):
        self.transport = transport

    def list_tools(self) -> list[str]:
        return list(ACTIONS)

    def call(self, name: str, args: dict) -> dict:
        inner = "".join(f"<clm:{k}>{args[k]}</clm:{k}>" for k in PARAMS[name] if k in args)
        body = (
            f'<soap:Envelope xmlns:soap="{SOAP_NS}" xmlns:clm="{CLM_NS}"><soap:Body>'
            f"<clm:{name}>{inner}</clm:{name}></soap:Body></soap:Envelope>"
        ).encode()
        status, raw = self.transport.post(name, body)
        answer = ET.fromstring(raw).find(f"{{{SOAP_NS}}}Body")[0]
        if answer.tag == f"{{{SOAP_NS}}}Fault":
            return {"error": answer.findtext("faultcode")}
        return _flatten(answer) or {}
