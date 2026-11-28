"""wxkit: drive a Linux WeChat 4.1.13 client from code.

Layers (each usable on its own):

* :mod:`wxkit.sandbox`  – long-running sandboxed clients (own account, own data, own bus)
* :mod:`wxkit.instance` – which process / account a client is (host or sandbox:<name>)
* :mod:`wxkit.qr`       – login QR payload + scan status
* :mod:`wxkit.native`   – low level: session list, contacts, native message rows, send
* :mod:`wxkit.media`    – decrypt images / video frames / stickers
* :mod:`wxkit.client`   – Wechaty/itchat-style Bot, Contact, Room, Message, FileBox
* :mod:`wxkit.server`   – the same over HTTP + SSE (``wxkit serve``)
"""

from .client import (
    ATTACHMENT, CARD, MAP, NOTE, PICTURE, RECORDING, SHARING, TEXT, VIDEO,
    Bot, Contact, ContactType, FileBox, Image, Message, MessageType, Quote, Room, chunk_text,
)
from .errors import DeliveryError, NativeError
from .instance import Instance
from .qr import LoginQR, ScanStatus
from .sandbox import Sandbox

Wechaty = Bot          # familiar name

__all__ = [
    "Bot", "Wechaty", "Contact", "Room", "Message", "MessageType", "ContactType", "FileBox", "Image",
    "Quote", "ScanStatus", "LoginQR", "Instance", "Sandbox", "DeliveryError", "NativeError", "chunk_text",
    "TEXT", "PICTURE", "RECORDING", "ATTACHMENT", "VIDEO", "MAP", "CARD", "NOTE", "SHARING",
]
