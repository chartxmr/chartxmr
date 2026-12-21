#!/usr/bin/env python3
"""Read-only check: ask the local RetoSwap daemon for the current network alert.

Prints the alert text, version and flags (never the API password). Nothing is
changed or sent anywhere. Run through deploy/haveno/alert-check.sh.
"""
from __future__ import annotations

import glob
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CANDIDATES = [os.path.join(HERE, "..", "..", "haveno_grpc"), "/opt/chartxmr/haveno_grpc"] + sorted(
    glob.glob("/home/*/*/haveno_grpc"))


def main() -> int:
    address = os.environ.get("HAVENO_GRPC", "")
    password = os.environ.get("HAVENO_API_PASSWORD", "")
    if not address or not password:
        print("HAVENO_GRPC / HAVENO_API_PASSWORD not set (run through alert-check.sh)")
        return 2
    stub_dir = next((p for p in CANDIDATES if os.path.isfile(os.path.join(p, "grpc_pb2.py"))), "")
    if not stub_dir:
        print("gRPC stubs not found")
        return 2
    sys.path.insert(0, stub_dir)
    import grpc
    import grpc_pb2
    import grpc_pb2_grpc
    from google.protobuf.json_format import MessageToDict

    try:
        with grpc.insecure_channel(address) as channel:
            stub = grpc_pb2_grpc.NotificationsStub(channel)
            reply = stub.GetAlert(grpc_pb2.GetAlertRequest(), metadata=(("password", password),), timeout=15.0)
    except grpc.RpcError as exc:
        print("GetAlert failed:", exc.code().name)
        return 1
    alert = MessageToDict(reply.alert, preserving_proto_field_name=True) if reply.HasField("alert") else {}
    if not alert.get("message"):
        print("No alert on this node right now.")
        return 0
    print("Alert:", str(alert.get("message"))[:300])
    print("Version:", alert.get("version", ""))
    print("Update info:", bool(alert.get("is_update_info")), "| Pre-release:", bool(alert.get("is_pre_release_info")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
