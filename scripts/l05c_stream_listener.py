#!/usr/bin/env python3
"""TCP receiver for L05C built-in wifi_recorder raw PCM stream."""
import argparse
import array
import math
import socket
import threading
import time

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=19000)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--out", default="live_pcm.raw")
    ap.add_argument("--max-connections", type=int, default=2)
    args = ap.parse_args()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.bind, args.port))
    srv.listen(4)
    srv.settimeout(0.25)
    print(f"[listener] listening on {args.bind}:{args.port} for {args.seconds}s", flush=True)

    deadline = time.time() + args.seconds
    lock = threading.Lock()
    chunks = []  # (conn_id, data)
    conn_stats = {}
    threads = []
    conn_counter = 0

    def handle(conn, cid, addr):
        nonlocal deadline
        conn.settimeout(0.25)
        total = 0
        print(f"[listener] connection {cid} from {addr}", flush=True)
        try:
            while time.time() < deadline:
                try:
                    data = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                with lock:
                    chunks.append(data)
                    total += len(data)
        finally:
            try:
                conn.close()
            except OSError:
                pass
            with lock:
                conn_stats[cid] = total
            print(f"[listener] connection {cid} closed, bytes={total}", flush=True)

    while time.time() < deadline and conn_counter < args.max_connections:
        try:
            conn, addr = srv.accept()
        except socket.timeout:
            continue
        conn_counter += 1
        t = threading.Thread(target=handle, args=(conn, conn_counter, addr), daemon=True)
        t.start()
        threads.append(t)

    # Wait for remaining time for active handlers
    for t in threads:
        t.join(timeout=max(0.1, deadline - time.time() + 1.0))
    srv.close()

    data = b"".join(chunks)
    open(args.out, "wb").write(data)
    print(f"[listener] total bytes={len(data)} out={args.out}", flush=True)
    print(f"[listener] connections={conn_counter} stats={conn_stats}", flush=True)
    if len(data) >= 6:
        # assume s16le 3ch 16k
        frames = len(data) // 6
        pcm = array.array("h")
        pcm.frombytes(data[:frames * 6])
        print(f"[listener] frames={frames} duration@16k={frames/16000:.2f}s rate={len(data)/args.seconds:.0f}B/s")
        for ch in range(3):
            vals = pcm[ch::3]
            if not vals:
                continue
            rms = math.sqrt(sum(v * v for v in vals) / len(vals))
            peak = max(abs(v) for v in vals)
            print(f"[listener] ch{ch}: rms={rms:.1f} peak={peak}")

if __name__ == "__main__":
    main()
