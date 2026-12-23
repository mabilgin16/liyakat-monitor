"""Pure-Python deterministic PDF 1.7 text & page-metadata extractor.

Uses only the Python standard library (zlib, struct, re) — zero external dependencies,
no system font dependency, no AGPLv3 runtime requirement.
Supports:
- Classic xref tables & PDF 1.5+ /Type /XRef streams (with PNG Up/Sub/None predictors)
- Compressed /Type /ObjStm object streams
- Ordered /Pages -> /Kids traversal for exact page enumeration and page_count
- Per-page /Resources /Font inheritance, /ToUnicode CMap decoding (bfchar & bfrange),
  and WinAnsiEncoding / Differences fallback
- Content stream text matrix tracking (q/Q, cm, BT/ET, Tm, Td, TD, T*, Tf, Tj, TJ, ', ")
- Coordinate-grouped line & column reconstruction preserving Turkish UTF-8
"""
from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


# --- Minimal PDF tokenizer & object parser ---

_TOKEN_RE = re.compile(
    rb"""
    (%[^\r\n]*)                         | # comment
    (\s+)                               | # whitespace
    (<<|>>)                             | # dict delimiters
    ([\[\]{}()])                        | # delimiters (note: '(' handled specially)
    (/[A-Za-z0-9_.+\-#$@&*;:,!?~']*)    | # name
    ([+\-]?(?:\d+\.\d*|\.\d+|\d+))      | # number
    (true|false|null)                   | # keywords
    ([A-Za-z]+)                           # bare keyword (R, obj, endobj, etc.)
    """,
    re.VERBOSE,
)

# WinAnsi (CP1252) extras for Turkish PDFs lacking ToUnicode
_WINANSI_TURKISH_EXTRA = {
    0xD0: "Ğ",
    0xDD: "İ",
    0xDE: "Ş",
    0xF0: "ğ",
    0xFD: "ı",
    0xFE: "ş",
}


@dataclass
class PdfRef:
    obj_num: int
    gen_num: int


def _decode_pdf_name(raw: bytes) -> str:
    if raw.startswith(b"/"):
        raw = raw[1:]
    def _unhex(m: re.Match[bytes]) -> bytes:
        return bytes([int(m.group(1), 16)])
    return re.sub(rb"#([0-9A-Fa-f]{2})", _unhex, raw).decode("latin-1")


def _read_literal_string(data: bytes, pos: int) -> Tuple[bytes, int]:
    """Read (...) starting after opening '('."""
    out = bytearray()
    depth = 1
    n = len(data)
    while pos < n and depth > 0:
        b = data[pos]
        pos += 1
        if b == 0x5C:  # backslash
            if pos >= n:
                break
            nxt = data[pos]
            pos += 1
            if nxt == ord("n"):
                out.append(0x0A)
            elif nxt == ord("r"):
                out.append(0x0D)
            elif nxt == ord("t"):
                out.append(0x09)
            elif nxt == ord("b"):
                out.append(0x08)
            elif nxt == ord("f"):
                out.append(0x0C)
            elif nxt in (ord("("), ord(")"), ord("\\")):
                out.append(nxt)
            elif nxt == 0x0D:
                if pos < n and data[pos] == 0x0A:
                    pos += 1
            elif nxt == 0x0A:
                pass
            elif 0x30 <= nxt <= 0x37:
                oct_digits = bytes([nxt])
                for _ in range(2):
                    if pos < n and 0x30 <= data[pos] <= 0x37:
                        oct_digits += bytes([data[pos]])
                        pos += 1
                    else:
                        break
                out.append(int(oct_digits, 8) & 0xFF)
            else:
                out.append(nxt)
        elif b == 0x28:  # '('
            depth += 1
            out.append(b)
        elif b == 0x29:  # ')'
            depth -= 1
            if depth > 0:
                out.append(b)
        else:
            out.append(b)
    return bytes(out), pos


def _read_hex_string(data: bytes, pos: int) -> Tuple[bytes, int]:
    """Read <...> starting after opening '<'."""
    end = data.find(b">", pos)
    if end == -1:
        end = len(data)
    raw = re.sub(rb"\s+", b"", data[pos:end])
    if len(raw) % 2 == 1:
        raw += b"0"
    try:
        val = bytes.fromhex(raw.decode("ascii"))
    except ValueError:
        val = b""
    return val, end + 1


def _skip_ws_comments(data: bytes, pos: int) -> int:
    n = len(data)
    while pos < n:
        c = data[pos]
        if c in (0, 9, 10, 12, 13, 32):
            pos += 1
        elif c == 0x25:  # %
            nl = data.find(b"\n", pos)
            cr = data.find(b"\r", pos)
            if nl == -1 and cr == -1:
                return n
            if nl == -1:
                pos = cr + 1
            elif cr == -1:
                pos = nl + 1
            else:
                pos = min(nl, cr) + 1
        else:
            break
    return pos


def _parse_obj(data: bytes, pos: int) -> Tuple[Any, int]:
    pos = _skip_ws_comments(data, pos)
    n = len(data)
    if pos >= n:
        return None, pos
    c = data[pos]

    if c == 0x3C:  # < or <<
        if pos + 1 < n and data[pos + 1] == 0x3C:
            pos += 2
            d: Dict[str, Any] = {}
            while pos < n:
                pos = _skip_ws_comments(data, pos)
                if pos + 1 < n and data[pos : pos + 2] == b">>":
                    pos += 2
                    break
                if pos >= n:
                    break
                if data[pos] != 0x2F:
                    pos += 1
                    continue
                key, pos = _parse_obj(data, pos)
                val, pos = _parse_obj(data, pos)
                if isinstance(key, str):
                    d[key] = val
            return d, pos
        else:
            return _read_hex_string(data, pos + 1)

    if c == 0x28:  # (
        return _read_literal_string(data, pos + 1)

    if c == 0x5B:  # [
        pos += 1
        arr: List[Any] = []
        while pos < n:
            pos = _skip_ws_comments(data, pos)
            if pos >= n:
                break
            if data[pos] == 0x5D:  # ]
                pos += 1
                break
            item, pos = _parse_obj(data, pos)
            arr.append(item)
        return arr, pos

    if c == 0x2F:  # /Name
        end = pos + 1
        while end < n and data[end] not in b" \t\r\n\f\x00()<>[]{}/%":
            end += 1
        return _decode_pdf_name(data[pos:end]), end

    # Number or indirect ref (e.g., "12 0 R")
    if c in b"+-0123456789.":
        end = pos + 1
        while end < n and data[end] in b"0123456789.":
            end += 1
        tok = data[pos:end]
        try:
            num: Any = float(tok) if b"." in tok else int(tok)
        except ValueError:
            return None, end
        if isinstance(num, int) and num >= 0:
            saved = end
            p2 = _skip_ws_comments(data, end)
            if p2 < n and data[p2] in b"0123456789":
                e2 = p2 + 1
                while e2 < n and data[e2] in b"0123456789":
                    e2 += 1
                p3 = _skip_ws_comments(data, e2)
                if p3 < n and data[p3] == ord("R") and (p3 + 1 >= n or data[p3 + 1] in b" \t\r\n\f\x00()<>[]{}/%"):
                    return PdfRef(num, int(data[p2:e2])), p3 + 1
            return num, saved
        return num, end

    # Keyword
    end = pos
    while end < n and data[end] not in b" \t\r\n\f\x00()<>[]{}/%":
        end += 1
    kw = data[pos:end]
    if kw == b"true":
        return True, end
    if kw == b"false":
        return False, end
    if kw == b"null":
        return None, end
    return kw.decode("latin-1"), end


def _apply_png_predictor(raw: bytes, columns: int, predictor: int) -> bytes:
    if predictor < 10 or columns <= 0:
        return raw
    stride = columns + 1
    if len(raw) % stride != 0:
        return raw
    out = bytearray()
    prev = bytearray(columns)
    for row_start in range(0, len(raw), stride):
        filt = raw[row_start]
        row = bytearray(raw[row_start + 1 : row_start + stride])
        if filt == 1:  # Sub
            for i in range(1, columns):
                row[i] = (row[i] + row[i - 1]) & 0xFF
        elif filt == 2:  # Up
            for i in range(columns):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif filt == 3:  # Average
            for i in range(columns):
                left = row[i - 1] if i > 0 else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif filt == 4:  # Paeth
            for i in range(columns):
                a = row[i - 1] if i > 0 else 0
                b = prev[i]
                c = prev[i - 1] if i > 0 else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        out.extend(row)
        prev = row
    return bytes(out)


def _decode_stream(d: Dict[str, Any], raw_stream: bytes) -> bytes:
    flt = d.get("Filter")
    parms = d.get("DecodeParms")
    filters = flt if isinstance(flt, list) else ([flt] if flt else [])
    parms_list = parms if isinstance(parms, list) else ([parms] if parms else [])
    data = raw_stream
    for i, f in enumerate(filters):
        if f in ("FlateDecode", "Fl"):
            try:
                data = zlib.decompress(data)
            except zlib.error:
                # Retry ignoring trailing bytes
                dec = zlib.decompressobj()
                try:
                    data = dec.decompress(data)
                except zlib.error:
                    return b""
            p = parms_list[i] if i < len(parms_list) else None
            if isinstance(p, dict):
                pred = int(p.get("Predictor", 1) or 1)
                cols = int(p.get("Columns", 1) or 1)
                if pred >= 10:
                    data = _apply_png_predictor(data, cols, pred)
        elif f in ("ASCIIHexDecode", "AHx"):
            cleaned = re.sub(rb"[^0-9A-Fa-f]", b"", data.split(b">")[0])
            if len(cleaned) % 2 == 1:
                cleaned += b"0"
            data = bytes.fromhex(cleaned.decode("ascii"))
    return data


def _extract_stream_bytes(data: bytes, after_dict: int, obj_dict: Dict[str, Any]) -> bytes:
    p = _skip_ws_comments(data, after_dict)
    if data[p : p + 6] != b"stream":
        return b""
    p += 6
    if p < len(data) and data[p : p + 2] == b"\r\n":
        p += 2
    elif p < len(data) and data[p : p + 1] in (b"\n", b"\r"):
        p += 1
    length = obj_dict.get("Length")
    if isinstance(length, int) and 0 <= length <= len(data) - p:
        raw = data[p : p + length]
    else:
        end = data.find(b"endstream", p)
        if end == -1:
            return b""
        raw = data[p:end].rstrip(b"\r\n")
    return raw


class PurePdfDocument:
    """Minimal, deterministic PDF 1.7 document reader."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.data = self.path.read_bytes()
        self.offsets: Dict[int, int] = {}
        self.compressed: Dict[int, Tuple[int, int]] = {}  # obj_num -> (objstm_num, idx)
        self.trailer: Dict[str, Any] = {}
        self._obj_cache: Dict[int, Any] = {}
        self._stream_cache: Dict[int, bytes] = {}
        self._objstm_cache: Dict[int, Dict[int, Tuple[int, bytes]]] = {}
        self._parse_xref()
        self._pages_cache: Optional[List[PdfRef]] = None

    def _parse_xref(self) -> None:
        m = list(re.finditer(rb"startxref\s+(\d+)", self.data))
        if m:
            start = int(m[-1].group(1))
            visited = set()
            self._load_xref_at(start, visited)
        # Safety net: also scan top-level direct objects if any missing
        for om in re.finditer(rb"(?:^|[\r\n])(\d+)\s+\d+\s+obj\b", self.data):
            num = int(om.group(1))
            if num not in self.offsets and num not in self.compressed:
                self.offsets[num] = om.start(1)

    def _load_xref_at(self, offset: int, visited: set[int]) -> None:
        if offset in visited or offset < 0 or offset >= len(self.data):
            return
        visited.add(offset)
        if self.data[offset : offset + 4] == b"xref":
            p = offset + 4
            n = len(self.data)
            while p < n:
                p = _skip_ws_comments(self.data, p)
                if self.data[p : p + 7] == b"trailer":
                    td, _ = _parse_obj(self.data, p + 7)
                    if isinstance(td, dict):
                        if not self.trailer:
                            self.trailer = td
                        prev = td.get("Prev")
                        if isinstance(prev, int):
                            self._load_xref_at(prev, visited)
                        xs = td.get("XRefStm")
                        if isinstance(xs, int):
                            self._load_xref_at(xs, visited)
                    break
                line_end = self.data.find(b"\n", p)
                if line_end == -1:
                    break
                header = self.data[p:line_end].strip().split()
                if len(header) != 2:
                    break
                first, count = int(header[0]), int(header[1])
                p = line_end + 1
                for i in range(count):
                    entry = self.data[p : p + 20]
                    p += 20
                    if len(entry) >= 18 and entry[17:18] == b"n":
                        obj_num = first + i
                        if obj_num not in self.offsets and obj_num not in self.compressed:
                            self.offsets[obj_num] = int(entry[:10])
        else:
            # XRef stream object
            hm = re.match(rb"\s*(\d+)\s+\d+\s+obj\b", self.data[offset : offset + 64])
            if not hm:
                return
            d, after = _parse_obj(self.data, offset + hm.end())
            if not isinstance(d, dict) or d.get("Type") != "XRef":
                return
            if not self.trailer:
                self.trailer = d
            raw = _extract_stream_bytes(self.data, after, d)
            dec = _decode_stream(d, raw)
            w = d.get("W", [1, 2, 1])
            w0, w1, w2 = int(w[0]), int(w[1]), int(w[2])
            rec_len = w0 + w1 + w2
            size = int(d.get("Size", 0))
            idx_arr = d.get("Index", [0, size])
            pos = 0
            for k in range(0, len(idx_arr), 2):
                first = int(idx_arr[k])
                count = int(idx_arr[k + 1])
                for i in range(count):
                    if pos + rec_len > len(dec):
                        break
                    b = dec[pos : pos + rec_len]
                    pos += rec_len
                    t = int.from_bytes(b[:w0], "big") if w0 > 0 else 1
                    f1 = int.from_bytes(b[w0 : w0 + w1], "big") if w1 > 0 else 0
                    f2 = int.from_bytes(b[w0 + w1 :], "big") if w2 > 0 else 0
                    obj_num = first + i
                    if obj_num not in self.offsets and obj_num not in self.compressed:
                        if t == 1:
                            self.offsets[obj_num] = f1
                        elif t == 2:
                            self.compressed[obj_num] = (f1, f2)
            prev = d.get("Prev")
            if isinstance(prev, int):
                self._load_xref_at(prev, visited)

    def _load_objstm(self, stm_num: int) -> Dict[int, Tuple[int, bytes]]:
        if stm_num in self._objstm_cache:
            return self._objstm_cache[stm_num]
        d = self.get_object(stm_num)
        raw = self.get_stream(stm_num)
        res: Dict[int, Tuple[int, bytes]] = {}
        if isinstance(d, dict) and raw:
            n_objs = int(d.get("N", 0))
            first = int(d.get("First", 0))
            header = raw[:first].decode("latin-1", "ignore").split()
            pairs: List[Tuple[int, int]] = []
            for i in range(0, min(len(header), n_objs * 2), 2):
                pairs.append((int(header[i]), int(header[i + 1])))
            for idx, (onum, off) in enumerate(pairs):
                start = first + off
                end = first + pairs[idx + 1][1] if idx + 1 < len(pairs) else len(raw)
                res[onum] = (idx, raw[start:end])
        self._objstm_cache[stm_num] = res
        return res

    def get_object(self, ref_or_num: Any) -> Any:
        if isinstance(ref_or_num, PdfRef):
            num = ref_or_num.obj_num
        elif isinstance(ref_or_num, int):
            num = ref_or_num
        else:
            return ref_or_num
        if num in self._obj_cache:
            return self._obj_cache[num]
        if num in self.offsets:
            off = self.offsets[num]
            hm = re.match(rb"\s*\d+\s+\d+\s+obj\b", self.data[off : off + 64])
            if not hm:
                return None
            obj, after = _parse_obj(self.data, off + hm.end())
            self._obj_cache[num] = obj
            if isinstance(obj, dict) and "Length" in obj:
                p = _skip_ws_comments(self.data, after)
                if self.data[p : p + 6] == b"stream":
                    raw = _extract_stream_bytes(self.data, after, obj)
                    self._stream_cache[num] = _decode_stream(obj, raw)
            return obj
        if num in self.compressed:
            stm_num, _ = self.compressed[num]
            stm_map = self._load_objstm(stm_num)
            if num in stm_map:
                obj, _ = _parse_obj(stm_map[num][1], 0)
                self._obj_cache[num] = obj
                return obj
        return None

    def get_stream(self, ref_or_num: Any) -> bytes:
        num = ref_or_num.obj_num if isinstance(ref_or_num, PdfRef) else ref_or_num
        if num in self._stream_cache:
            return self._stream_cache[num]
        if num in self.offsets:
            off = self.offsets[num]
            hm = re.match(rb"\s*\d+\s+\d+\s+obj\b", self.data[off : off + 64])
            if not hm:
                return b""
            obj, after = _parse_obj(self.data, off + hm.end())
            if isinstance(obj, dict):
                self._obj_cache[num] = obj
                # Resolve indirect /Length if needed
                length = obj.get("Length")
                if isinstance(length, PdfRef):
                    resolved_len = self.get_object(length)
                    if isinstance(resolved_len, int):
                        obj = dict(obj)
                        obj["Length"] = resolved_len
                raw = _extract_stream_bytes(self.data, after, obj)
                dec = _decode_stream(obj, raw)
                self._stream_cache[num] = dec
                return dec
        return b""

    def resolve(self, val: Any) -> Any:
        seen = 0
        while isinstance(val, PdfRef) and seen < 8:
            val = self.get_object(val)
            seen += 1
        return val

    def _collect_pages(self, node_ref: Any, inherited_resources: Optional[Dict[str, Any]], out: List[Tuple[Dict[str, Any], Dict[str, Any]]]) -> None:
        node = self.resolve(node_ref)
        if not isinstance(node, dict):
            return
        res = node.get("Resources")
        eff_res = dict(inherited_resources or {})
        if res is not None:
            res_dict = self.resolve(res)
            if isinstance(res_dict, dict):
                for k, v in res_dict.items():
                    if k == "Font" and isinstance(eff_res.get("Font"), dict):
                        merged_fonts = dict(eff_res["Font"])
                        fv = self.resolve(v)
                        if isinstance(fv, dict):
                            merged_fonts.update(fv)
                        eff_res["Font"] = merged_fonts
                    else:
                        eff_res[k] = self.resolve(v) if k == "Font" else v
        ntype = node.get("Type")
        if ntype == "Pages":
            kids = self.resolve(node.get("Kids")) or []
            for kid in kids:
                self._collect_pages(kid, eff_res, out)
        elif ntype == "Page":
            out.append((node, eff_res))

    def get_pages_with_resources(self) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
        root_ref = self.trailer.get("Root")
        if root_ref is None:
            # Find Catalog manually
            for num in list(self.offsets.keys()) + list(self.compressed.keys()):
                obj = self.get_object(num)
                if isinstance(obj, dict) and obj.get("Type") == "Catalog":
                    root_ref = PdfRef(num, 0)
                    break
        root = self.resolve(root_ref)
        if not isinstance(root, dict):
            return []
        pages_ref = root.get("Pages")
        out: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        self._collect_pages(pages_ref, None, out)
        return out

    @property
    def page_count(self) -> int:
        return len(self.get_pages_with_resources())

    # --- Font ToUnicode & Encoding ---

    def _parse_cmap(self, cmap_bytes: bytes) -> Tuple[Dict[bytes, str], int]:
        mapping: Dict[bytes, str] = {}
        key_len = 2

        def _hex_to_str(hx: bytes) -> str:
            if len(hx) % 2 == 1:
                hx = b"0" + hx
            b = bytes.fromhex(hx.decode("ascii"))
            if len(b) == 1:
                return chr(b[0])
            return b.decode("utf-16-be", "replace")

        # beginbfchar ... endbfchar
        for blk in re.finditer(rb"beginbfchar(.*?)endbfchar", cmap_bytes, re.S):
            for pair in re.finditer(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk.group(1)):
                src = bytes.fromhex(pair.group(1).decode("ascii"))
                dst = _hex_to_str(pair.group(2))
                mapping[src] = dst
                key_len = len(src)

        # beginbfrange ... endbfrange
        for blk in re.finditer(rb"beginbfrange(.*?)endbfrange", cmap_bytes, re.S):
            body = blk.group(1)
            # Form 1: <start> <end> <dst_start>
            for m in re.finditer(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", body):
                s_hex, e_hex, d_hex = m.group(1), m.group(2), m.group(3)
                klen = len(s_hex) // 2
                key_len = klen
                s_int = int(s_hex, 16)
                e_int = int(e_hex, 16)
                d_int = int(d_hex, 16)
                if e_int - s_int <= 4096:
                    for code in range(s_int, e_int + 1):
                        src = code.to_bytes(klen, "big")
                        dst_cp = d_int + (code - s_int)
                        if dst_cp <= 0xFFFF:
                            mapping[src] = chr(dst_cp)
                        else:
                            mapping[src] = dst_cp.to_bytes(len(d_hex) // 2, "big").decode("utf-16-be", "replace")
            # Form 2: <start> <end> [ <dst1> <dst2> ... ]
            for m in re.finditer(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\[(.*?)\]", body, re.S):
                s_hex, e_hex, arr = m.group(1), m.group(2), m.group(3)
                klen = len(s_hex) // 2
                key_len = klen
                s_int = int(s_hex, 16)
                dsts = re.findall(rb"<([0-9A-Fa-f]+)>", arr)
                for off, dh in enumerate(dsts):
                    src = (s_int + off).to_bytes(klen, "big")
                    mapping[src] = _hex_to_str(dh)

        return mapping, key_len

    def _build_font_decoder(self, font_ref: Any) -> Tuple[Optional[Dict[bytes, str]], int, Dict[int, str], bool]:
        font = self.resolve(font_ref)
        if not isinstance(font, dict):
            return None, 1, {}, False
        subtype = font.get("Subtype", "")
        is_type0 = subtype == "Type0"
        tounicode_ref = font.get("ToUnicode")
        cmap: Optional[Dict[bytes, str]] = None
        key_len = 2 if is_type0 else 1
        if tounicode_ref is not None:
            cmap_bytes = self.get_stream(tounicode_ref)
            if cmap_bytes:
                cmap, key_len = self._parse_cmap(cmap_bytes)

        diffs: Dict[int, str] = {}
        enc = self.resolve(font.get("Encoding"))
        if isinstance(enc, dict):
            diff_arr = self.resolve(enc.get("Differences"))
            if isinstance(diff_arr, list):
                code = 0
                for item in diff_arr:
                    if isinstance(item, int):
                        code = item
                    elif isinstance(item, str):
                        ch = _glyph_name_to_char(item)
                        if ch:
                            diffs[code] = ch
                        code += 1
        return cmap, key_len, diffs, is_type0

    def _decode_text_bytes(self, raw: bytes, decoder: Tuple[Optional[Dict[bytes, str]], int, Dict[int, str], bool]) -> str:
        cmap, key_len, diffs, is_type0 = decoder
        if cmap:
            out: List[str] = []
            step = key_len if key_len in (1, 2) else (2 if is_type0 else 1)
            i = 0
            while i < len(raw):
                chunk = raw[i : i + step]
                if chunk in cmap:
                    out.append(cmap[chunk])
                    i += step
                elif len(chunk) == 2 and raw[i : i + 1] in cmap:
                    out.append(cmap[raw[i : i + 1]])
                    i += 1
                else:
                    if step == 1:
                        b = raw[i]
                        out.append(diffs.get(b) or _WINANSI_TURKISH_EXTRA.get(b) or bytes([b]).decode("cp1252", "replace"))
                    i += step
            return "".join(out)
        # Fallback: WinAnsi + Turkish + Differences
        out = []
        for b in raw:
            if b in diffs:
                out.append(diffs[b])
            elif b in _WINANSI_TURKISH_EXTRA:
                out.append(_WINANSI_TURKISH_EXTRA[b])
            else:
                out.append(bytes([b]).decode("cp1252", "replace"))
        return "".join(out)

    def extract_pages_fragments(self) -> List[List[Tuple[float, float, str]]]:
        """Extract raw positioned text fragments (y, x, text) per page (1-indexed via enumerate)."""
        pages_out: List[List[Tuple[float, float, str]]] = []
        for page_dict, res_dict in self.get_pages_with_resources():
            contents = page_dict.get("Contents")
            stream_parts: List[bytes] = []
            if isinstance(contents, list):
                for c in contents:
                    s = self.get_stream(c)
                    if s:
                        stream_parts.append(s)
            elif contents is not None:
                c_res = self.resolve(contents)
                if isinstance(c_res, list):
                    for c in c_res:
                        s = self.get_stream(c)
                        if s:
                            stream_parts.append(s)
                else:
                    s = self.get_stream(contents)
                    if s:
                        stream_parts.append(s)
            content = b"\n".join(stream_parts)
            if not content:
                pages_out.append([])
                continue
            fonts_obj = self.resolve(res_dict.get("Font")) or {}
            font_decoders: Dict[str, Tuple[Optional[Dict[bytes, str]], int, Dict[int, str], bool]] = {}
            if isinstance(fonts_obj, dict):
                for fname, fref in fonts_obj.items():
                    font_decoders[fname] = self._build_font_decoder(fref)
            pages_out.append(self._collect_fragments(content, font_decoders))
        return pages_out

    def extract_pages_text(self) -> List[str]:
        """Extract ordered UTF-8 text for every page using coordinate-based line grouping."""
        pages_out: List[str] = []
        for fragments in self.extract_pages_fragments():
            pages_out.append(self._format_fragments(fragments))
        return pages_out

    def _collect_fragments(
        self,
        content: bytes,
        font_decoders: Dict[str, Tuple[Optional[Dict[bytes, str]], int, Dict[int, str], bool]],
    ) -> List[Tuple[float, float, str]]:
        # Placed fragments: (y_rounded, x, text)
        fragments: List[Tuple[float, float, str]] = []
        ctm_stack: List[Tuple[float, float, float, float, float, float]] = []
        ctm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        tm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        tlm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        leading = 0.0
        cur_font_dec: Tuple[Optional[Dict[bytes, str]], int, Dict[int, str], bool] = (None, 1, {}, False)
        cur_font_size = 10.0

        def mat_mul(m1, m2):
            a1, b1, c1, d1, e1, f1 = m1
            a2, b2, c2, d2, e2, f2 = m2
            return (
                a1 * a2 + b1 * c2,
                a1 * b2 + b1 * d2,
                c1 * a2 + d1 * c2,
                c1 * b2 + d1 * d2,
                e1 * a2 + f1 * c2 + e2,
                e1 * b2 + f1 * d2 + f2,
            )

        operands: List[Any] = []
        pos = 0
        n = len(content)
        while pos < n:
            pos = _skip_ws_comments(content, pos)
            if pos >= n:
                break
            c = content[pos]
            if c in (0x28, 0x3C, 0x5B, 0x2F) or c in b"+-0123456789.":
                val, pos = _parse_obj(content, pos)
                operands.append(val)
                continue
            # Operator
            end = pos
            while end < n and content[end] not in b" \t\r\n\f\x00()<>[]{}/%":
                end += 1
            if end == pos:
                pos += 1
                continue
            op = content[pos:end].decode("latin-1")
            pos = end

            if op == "q":
                ctm_stack.append(ctm)
            elif op == "Q":
                if ctm_stack:
                    ctm = ctm_stack.pop()
            elif op == "cm" and len(operands) >= 6:
                nums = [float(x) for x in operands[-6:] if isinstance(x, (int, float))]
                if len(nums) == 6:
                    ctm = mat_mul(tuple(nums), ctm)
            elif op == "BT":
                tm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
                tlm = tm
            elif op == "Tf" and len(operands) >= 2:
                fname = operands[-2]
                fsize = operands[-1]
                if isinstance(fname, str) and fname in font_decoders:
                    cur_font_dec = font_decoders[fname]
                if isinstance(fsize, (int, float)):
                    cur_font_size = abs(float(fsize))
            elif op == "TL" and operands:
                if isinstance(operands[-1], (int, float)):
                    leading = float(operands[-1])
            elif op == "Tm" and len(operands) >= 6:
                nums = [float(x) for x in operands[-6:] if isinstance(x, (int, float))]
                if len(nums) == 6:
                    tm = tuple(nums)
                    tlm = tm
            elif op == "Td" and len(operands) >= 2:
                tx, ty = operands[-2], operands[-1]
                if isinstance(tx, (int, float)) and isinstance(ty, (int, float)):
                    tlm = mat_mul((1.0, 0.0, 0.0, 1.0, float(tx), float(ty)), tlm)
                    tm = tlm
            elif op == "TD" and len(operands) >= 2:
                tx, ty = operands[-2], operands[-1]
                if isinstance(tx, (int, float)) and isinstance(ty, (int, float)):
                    leading = -float(ty)
                    tlm = mat_mul((1.0, 0.0, 0.0, 1.0, float(tx), float(ty)), tlm)
                    tm = tlm
            elif op == "T*":
                tlm = mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -leading), tlm)
                tm = tlm
            elif op in ("Tj", "'", '"') and operands:
                if op in ("'", '"'):
                    tlm = mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -leading), tlm)
                    tm = tlm
                raw = operands[-1]
                if isinstance(raw, bytes):
                    txt = self._decode_text_bytes(raw, cur_font_dec)
                    if txt:
                        eff = mat_mul(tm, ctm)
                        fragments.append((eff[5], eff[4], txt))
                        # Advance tx conservatively based on text length
                        scale = max(abs(eff[0]), abs(cur_font_size) * 0.5, 4.0)
                        tm = mat_mul((1.0, 0.0, 0.0, 1.0, len(txt) * 0.45 * cur_font_size, 0.0), tm)
            elif op == "TJ" and operands and isinstance(operands[-1], list):
                eff = mat_mul(tm, ctm)
                y_val, x_val = eff[5], eff[4]
                buf: List[str] = []
                shift_acc = 0.0
                for item in operands[-1]:
                    if isinstance(item, bytes):
                        t = self._decode_text_bytes(item, cur_font_dec)
                        if t:
                            buf.append(t)
                    elif isinstance(item, (int, float)):
                        # Large negative adjustment indicates space between words
                        if item < -180:
                            buf.append(" ")
                        shift_acc += (-float(item) / 1000.0) * cur_font_size
                joined = "".join(buf)
                if joined:
                    fragments.append((y_val, x_val, joined))
                    tm = mat_mul((1.0, 0.0, 0.0, 1.0, shift_acc + len(joined) * 0.45 * cur_font_size, 0.0), tm)
            operands.clear()

        return fragments

    def _format_fragments(self, fragments: List[Tuple[float, float, str]]) -> str:
        if not fragments:
            return ""

        # Group by y coordinate (tolerance 2.4pt), sort top-to-bottom (y descending), then left-to-right (x ascending)
        fragments = sorted(fragments, key=lambda f: (-f[0], f[1]))
        lines: List[List[Tuple[float, float, str]]] = []
        for frag in fragments:
            if lines and abs(lines[-1][0][0] - frag[0]) <= 2.4:
                lines[-1].append(frag)
            else:
                lines.append([frag])

        out_lines: List[str] = []
        for line in lines:
            line.sort(key=lambda f: f[1])
            parts: List[str] = []
            prev_x = None
            prev_len = 0
            for _, x, txt in line:
                t = txt.replace("\r", " ").replace("\n", " ")
                if prev_x is not None:
                    gap = x - (prev_x + prev_len * 3.8)
                    if gap > 22:
                        parts.append("   ")
                    elif gap > 3 and not (parts[-1].endswith(" ") or t.startswith(" ")):
                        parts.append(" ")
                parts.append(t)
                prev_x = x
                prev_len = len(t)
            joined = "".join(parts).strip()
            if joined:
                out_lines.append(joined)
        return "\n".join(out_lines)


def _glyph_name_to_char(name: str) -> Optional[str]:
    table = {
        "space": " ",
        "Gbreve": "Ğ",
        "gbreve": "ğ",
        "Idotaccent": "İ",
        "dotlessi": "ı",
        "Scedilla": "Ş",
        "scedilla": "ş",
        "Ccedilla": "Ç",
        "ccedilla": "ç",
        "Odieresis": "Ö",
        "odieresis": "ö",
        "Udieresis": "Ü",
        "udieresis": "ü",
        "endash": "–",
        "emdash": "—",
        "hyphen": "-",
        "period": ".",
        "comma": ",",
        "colon": ":",
        "semicolon": ";",
        "parenleft": "(",
        "parenright": ")",
        "slash": "/",
        "bullet": "•",
    }
    if name in table:
        return table[name]
    if len(name) == 1:
        return name
    if name.startswith("uni") and len(name) == 7:
        try:
            return chr(int(name[3:], 16))
        except ValueError:
            return None
    return None
