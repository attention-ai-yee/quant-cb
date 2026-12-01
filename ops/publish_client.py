"""Submit generated month-end files to the server's repository-scoped relay."""

import base64
import json
import os
import socket
import sys
from pathlib import Path


def request(message):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(180)
        sock.connect(os.environ["QUANT_CB_PUBLISH_SOCKET"])
        sock.sendall(json.dumps(message).encode())
        sock.shutdown(socket.SHUT_WR)
        with sock.makefile("rb") as stream:
            response = json.loads(stream.readline(4096))
    if "commit" not in response:
        raise RuntimeError(f"Monthly archive relay: {response['error']}")
    return response["commit"]


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        print(request({"probe": True}))
    else:
        folder = Path(sys.argv[1])
        files = {}
        for path in folder.rglob("*"):
            if path.is_symlink() or not path.resolve().is_relative_to(folder.resolve()):
                raise ValueError("Unexpected path in monthly export")
            if path.is_file():
                files[path.relative_to(folder).as_posix()] = base64.b64encode(
                    path.read_bytes()
                ).decode()
        print(request({"month": sys.argv[2], "files": files}))
