"""Minimal client for the aGate's local "Direct Connect" socket (TCP 9000).

Used only for the export cap, which the aGate does not expose over
SunSpec Modbus. The cap is the field ``maxExportPower`` (watts, -1 means
no cap) in command 1903, the solar / PV configuration block.

Frame codec and envelope are taken from npds188/homeassistant-franklinwh-local
(MIT licence, Copyright (c) 2026 npds188): one JSON frame per request on a
fresh TCP connection; the first two fields are clear text and every later
byte i is shifted by (i + len(header) + key), key = sum(equipNo bytes) & 0xFF.
The reply's cmdType is the request's + 1.

Write recipe for 1903 (tested by hand on V10R11 firmware, Dec 2026): read the
whole block with opt 0, send the whole block back with opt 1 and only
maxExportPower changed, then read it again to confirm. A 1903 write reply
just echoes the block with no result code, so the re-read is the only check.
"""
from __future__ import annotations

import asyncio
import json
import time
import zlib
from typing import Any

DC_PORT = 9000
LOGIN_EQUIP_NO = "00000000"
CMD_IDENTIFY = 1101
CMD_SOLAR_PV = 1903
FIELD_MAX_EXPORT = "maxExportPower"
# Fields the aGate adds to a reply that are not part of the stored block.
_REPLY_ONLY = ("opt", "result", "reason")


class DirectConnectError(Exception):
    """Talking to the aGate over Direct Connect failed."""


def _key(equip_no: str) -> int:
    return sum(equip_no.encode()) & 0xFF


def _encode(obj_json: str, equip_no: str) -> bytes:
    parts = obj_json.split(",")
    header = (parts[0] + "," + parts[1] + ",").encode()
    rest = ",".join(parts[2:]).encode()
    k = _key(equip_no)
    return header + bytes((b + i + len(header) + k) & 0xFF for i, b in enumerate(rest))


def _decode(buf: bytes) -> dict[str, Any] | None:
    first = buf.find(b",")
    second = buf.find(b",", first + 1) if first >= 0 else -1
    if second < 0:
        return None
    header = buf[: second + 1]
    try:
        equip_no = json.loads(buf[:second].decode() + "}").get("equipNo", "")
    except ValueError:
        return None
    k = _key(equip_no)
    body = bytes((b - i - len(header) - k) & 0xFF for i, b in enumerate(buf[second + 1 :]))
    try:
        obj, _ = json.JSONDecoder().raw_decode(header.decode() + body.decode("utf-8", "replace"))
    except ValueError:
        return None
    return obj


class DirectConnectClient:
    """Serialised request/response client, one TCP connection per request."""

    def __init__(self, host: str, port: int = DC_PORT, timeout: float = 8.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.equip_no: str | None = None
        self._snno = 0
        self._lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    def _build(self, cmd: int, data: dict[str, Any], equip_no: str) -> str:
        self._snno = (self._snno % 65535) + 1
        raw = json.dumps(data, separators=(",", ":"))
        blob = raw.encode()
        env = json.dumps(
            {
                "cmdType": cmd,
                "equipNo": equip_no,
                "type": 0,
                "timeStamp": int(time.time()),
                "snno": self._snno,
                "len": len(blob),
                "crc": f"{zlib.crc32(blob):08X}",
                "dataArea": "DATA",
            },
            separators=(",", ":"),
        )
        return env.replace('"DATA"', raw)

    async def _exchange(self, frame: bytes) -> dict[str, Any]:
        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            writer.write(frame)
            await writer.drain()
            buf = b""
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    raise DirectConnectError("connection closed before a full reply")
                buf += chunk
                obj = _decode(buf)
                if obj is not None:
                    return obj
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def request(
        self, cmd: int, data: dict[str, Any], *, allow_error_result: bool = False
    ) -> dict[str, Any]:
        equip_no = self.equip_no or LOGIN_EQUIP_NO
        frame = _encode(self._build(cmd, data, equip_no), equip_no)
        async with self._lock:
            try:
                reply = await asyncio.wait_for(self._exchange(frame), self.timeout)
            except (OSError, asyncio.TimeoutError) as err:
                raise DirectConnectError(f"cmd {cmd}: {type(err).__name__} {err}") from err
        if reply.get("cmdType") != cmd + 1:
            raise DirectConnectError(f"cmd {cmd}: rejected (reply cmdType {reply.get('cmdType')})")
        area = reply.get("dataArea")
        if not isinstance(area, dict):
            raise DirectConnectError(f"cmd {cmd}: reply has no data")
        if not allow_error_result and area.get("result") not in (0, None):
            raise DirectConnectError(
                f"cmd {cmd}: aGate returned result {area.get('result')}, reason {area.get('reason')}"
            )
        return area

    async def _ensure_identified(self) -> None:
        if self.equip_no:
            return
        # 1101 answers result 1 while still carrying the serial.
        info = await self.request(CMD_IDENTIFY, {"opt": 0}, allow_error_result=True)
        serial = info.get("IBG_SN")
        if not serial:
            raise DirectConnectError("aGate did not report its serial (cmd 1101)")
        self.equip_no = serial

    async def _read_pv_block(self) -> dict[str, Any]:
        await self._ensure_identified()
        area = await self.request(CMD_SOLAR_PV, {"opt": 0})
        block = {k: v for k, v in area.items() if k not in _REPLY_ONLY}
        if FIELD_MAX_EXPORT not in block:
            raise DirectConnectError("cmd 1903: block has no maxExportPower field")
        return block

    async def async_get_max_export_w(self) -> int:
        """Return the export cap in watts (-1 = no cap)."""
        return int((await self._read_pv_block())[FIELD_MAX_EXPORT])

    async def async_set_max_export_w(self, watts: int) -> tuple[int, list[str]]:
        """Write the export cap by full-block read-modify-write, then confirm.

        Returns the value read back and the names of any other fields whose
        value differs after the write (for logging). Raises if the read-back
        cap is not the value written.
        """
        async with self._write_lock:
            block = await self._read_pv_block()
            if int(block[FIELD_MAX_EXPORT]) == watts:
                return watts, []
            new_block = dict(block)
            new_block[FIELD_MAX_EXPORT] = int(watts)
            await self.request(CMD_SOLAR_PV, {"opt": 1, **new_block}, allow_error_result=True)
            await asyncio.sleep(1.0)
            after = await self._read_pv_block()
            got = int(after[FIELD_MAX_EXPORT])
            if got != watts:
                raise DirectConnectError(f"cmd 1903: wrote {watts} W but aGate reads back {got} W")
            changed = [
                k for k in block if k != FIELD_MAX_EXPORT and after.get(k) != block.get(k)
            ]
            return got, sorted(changed)
