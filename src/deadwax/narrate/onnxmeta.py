"""An ONNX model's ``metadata_props``, read without the ``onnx`` package.

Kokoro carries its own voice list there (``speaker2id``), so a voice name maps
to a sid from the model rather than from a number copied out of a README. The
file is a protobuf ``ModelProto``; this walks its top-level fields, seeking
past the graph rather than reading 300 MB, and decodes only field 14.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path
    from typing import BinaryIO

METADATA_PROPS = 14
_VARINT, _FIXED64, _LENGTH, _FIXED32 = 0, 1, 2, 5
_FIXED_SIZES = {_FIXED64: 8, _FIXED32: 4}


class OnnxMetadataError(Exception):
    """The file is not a protobuf this reader can walk."""


def metadata(path: Path) -> dict[str, str]:
    """Every ``metadata_props`` entry of the model at ``path``."""
    found: dict[str, str] = {}
    with path.open("rb") as model:
        while (key := _varint(model)) is not None:
            number, kind = key >> 3, key & 7
            if kind == _VARINT:
                _required_varint(model)
            elif kind in _FIXED_SIZES:
                model.seek(_FIXED_SIZES[kind], 1)
            elif kind == _LENGTH:
                size = _required_varint(model)
                if number == METADATA_PROPS:
                    name, value = _entry(model.read(size))
                    found[name] = value
                else:
                    model.seek(size, 1)
            else:
                raise OnnxMetadataError(f"{path.name}: unsupported wire type {kind}")
    return found


def _entry(data: bytes) -> tuple[str, str]:
    """A ``StringStringEntryProto``: field 1 the key, field 2 the value."""
    fields: dict[int, str] = {}
    offset = 0
    while offset < len(data):
        key, offset = _varint_at(data, offset)
        size, offset = _varint_at(data, offset)
        if key & 7 != _LENGTH:
            raise OnnxMetadataError("a metadata entry holds something other than strings")
        fields[key >> 3] = data[offset : offset + size].decode()
        offset += size
    return fields.get(1, ""), fields.get(2, "")


def _varint(stream: BinaryIO) -> int | None:
    result = shift = 0
    while byte := stream.read(1):
        result |= (byte[0] & 0x7F) << shift
        if byte[0] < 0x80:
            return result
        shift += 7
    if shift:
        raise OnnxMetadataError("the file ends inside a number")
    return None


def _required_varint(stream: BinaryIO) -> int:
    value = _varint(stream)
    if value is None:
        raise OnnxMetadataError("the file ends where a length was due")
    return value


def _varint_at(data: bytes, offset: int) -> tuple[int, int]:
    result = shift = 0
    while offset < len(data):
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, offset
        shift += 7
    raise OnnxMetadataError("a metadata entry ends inside a number")
