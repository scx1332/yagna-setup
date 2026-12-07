#!/usr/bin/env python3
"""Minimal userspace NAT for one yagna node. Needs no root or firewall changes.

The node talks to the relay through this process, so the relay sees the node at
127.0.0.1:<external-port>. As on a real NAT, inbound packets are accepted only
from the relay's own port. The relay's IP check (sent from another socket) and
direct packets from other nodes are dropped, so the relay reports no public
endpoint for the node and traffic to it has to be forwarded by the relay.

The external port stays fixed across node restarts, like a NAT mapping or port
forward for a node with a fixed YA_NET_BIND_URL port.
"""
import argparse
import select
import socket


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen-port", type=int, required=True)
    parser.add_argument("--external-port", type=int, required=True)
    parser.add_argument("--relay-port", type=int, required=True)
    args = parser.parse_args()

    relay = ("127.0.0.1", args.relay_port)
    inside = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    inside.bind(("127.0.0.1", args.listen_port))
    outside = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    outside.bind(("127.0.0.1", args.external_port))

    node = None
    while True:
        readable, _, _ = select.select([inside, outside], [], [])
        for sock in readable:
            try:
                data, src = sock.recvfrom(65535)
                if sock is inside:
                    node = src
                    outside.sendto(data, relay)
                elif src == relay and node is not None:
                    inside.sendto(data, node)
            except ConnectionRefusedError:
                # Previous send hit a closed port, e.g. the node is restarting.
                pass


if __name__ == "__main__":
    main()
