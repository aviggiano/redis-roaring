#!/usr/bin/env python3
import binascii
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from urllib.request import urlretrieve
from zipfile import ZipFile


REPO_ROOT = Path(__file__).resolve().parents[2]
TOOL_PATH = REPO_ROOT / "tools" / "redis-bitmap-migrate.py"
MODULE_NAME = "redis_bitmap_migrate_under_test"
REALDATA_BASE_URL = "https://raw.githubusercontent.com/RoaringBitmap/real-roaring-datasets/master"
INTEGER_RE = re.compile(r"\d+")

spec = importlib.util.spec_from_file_location(MODULE_NAME, TOOL_PATH)
migrate = importlib.util.module_from_spec(spec)
sys.modules[MODULE_NAME] = migrate
spec.loader.exec_module(migrate)


def encode_resp(value):
    if isinstance(value, Exception):
        return b"-%s\r\n" % str(value).encode()
    if isinstance(value, bytes):
        return b"$%d\r\n%s\r\n" % (len(value), value)
    if isinstance(value, str):
        data = value.encode()
        return b"+%s\r\n" % data
    if isinstance(value, int):
        return b":%d\r\n" % value
    if value is None:
        return b"$-1\r\n"
    if isinstance(value, list):
        return b"*%d\r\n" % len(value) + b"".join(encode_resp(item) for item in value)
    raise TypeError(value)


def read_resp_command(fp):
    line = fp.readline()
    if not line:
        return None
    if not line.startswith(b"*"):
        raise AssertionError(f"expected RESP array, got {line!r}")
    count = int(line[1:-2])
    command = []
    for _ in range(count):
        bulk = fp.readline()
        if not bulk.startswith(b"$"):
            raise AssertionError(f"expected RESP bulk, got {bulk!r}")
        size = int(bulk[1:-2])
        data = fp.read(size)
        if fp.read(2) != b"\r\n":
            raise AssertionError("bulk did not end with CRLF")
        command.append(data)
    return command


class FakeRedisServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        mode,
        *args,
        source_type="reroaring",
        bits=None,
        expire_at_ms=None,
        mutate_after_range=False,
        deny_commands=None,
    ):
        self.mode = mode
        self.deny_commands = {
            name.upper().encode() if isinstance(name, str) else name.upper()
            for name in (deny_commands or ())
        }
        self.source_type = source_type
        if bits is None:
            self.bits = {b"foo": {1, 2, 5, 100}}
        elif isinstance(bits, dict):
            self.bits = {
                key if isinstance(key, bytes) else str(key).encode("utf-8"): set(values)
                for key, values in bits.items()
            }
        else:
            self.bits = {b"foo": set(bits)}
        if expire_at_ms is None:
            self.source_expire_at_ms = {}
        elif isinstance(expire_at_ms, dict):
            self.source_expire_at_ms = {
                key if isinstance(key, bytes) else str(key).encode("utf-8"): int(value)
                for key, value in expire_at_ms.items()
            }
        else:
            self.source_expire_at_ms = {key: int(expire_at_ms) for key in self.bits}
        self.mutate_after_range = mutate_after_range
        self.mutated_range_keys = set()
        self.target = {}
        self.target_byte_len = {}
        self.target_expire_at_ms = {}
        self.target_dump_payloads = {}
        self.target_dump_counter = 0
        self.commands = []
        self.replies = {}
        super().__init__(*args)

    def enable_cluster(self):
        # One primary owns two ranges. The replica must never be contacted.
        primary = [b"127.0.0.1", self.server_address[1], b"primary"]
        replica = [b"127.0.0.1", 1, b"replica"]
        self.replies.update({
            (b"INFO", b"cluster"): b"cluster_enabled:1\r\n",
            (b"CLUSTER", b"SLOTS"): [[0, 8191, primary, replica], [8192, 16383, primary]],
            (b"CLUSTER", b"INFO"): b"cluster_state:ok\r\ncluster_slots_ok:16384\r\n",
            (b"CLUSTER", b"NODES"): b"primary 127.0.0.1:6379@16379 myself,master - 0 0 1 connected 0-16383",
        })


class FakeRedisHandler(socketserver.BaseRequestHandler):
    def handle(self):
        fp = self.request.makefile("rb")
        while True:
            command = read_resp_command(fp)
            if command is None:
                return
            self.server.commands.append(command)
            try:
                reply = self.dispatch(command)
            except Exception as exc:
                self.request.sendall(b"-ERR " + str(exc).encode() + b"\r\n")
                continue
            self.request.sendall(encode_resp(reply))

    def dispatch(self, command):
        if tuple(command) in self.server.replies:
            return self.server.replies[tuple(command)]
        name = command[0].upper()
        if name == b"PING":
            return "PONG"
        if name == b"SELECT":
            return "OK"
        if name == b"INFO":
            return b"# Cluster\r\ncluster_enabled:0\r\n"
        if self.server.mode == "source":
            return self.source(command, name)
        return self.target(command, name)

    def source(self, command, name):
        key = command[1] if len(command) > 1 else b""
        if name == b"SCAN":
            return [b"0", list(self.server.bits)]
        if name == b"EXISTS":
            return 1 if key in self.server.bits else 0
        if name.startswith(b"R64.") and self.server.source_type != "roaring64":
            raise RuntimeError("WRONGTYPE")
        if name.startswith(b"R.") and self.server.source_type != "reroaring":
            raise RuntimeError("WRONGTYPE")
        if name in {b"R.BITCOUNT", b"R64.BITCOUNT"}:
            return len(self.server.bits[key])
        if name in {b"R.MIN", b"R64.MIN"}:
            values = self.server.bits[key]
            return min(values) if values else -1
        if name in {b"R.MAX", b"R64.MAX"}:
            values = self.server.bits[key]
            return max(values) if values else -1
        if name == b"PEXPIRETIME":
            return self.server.source_expire_at_ms.get(key, -1)
        if name == b"DUMP":
            return b"source-payload"
        if name in {b"R.RANGEINTARRAY", b"R64.RANGEINTARRAY"}:
            values = sorted(self.server.bits[key])
            start = int(command[2])
            end = int(command[3])
            reply = values[start:end + 1]
            if self.server.mutate_after_range and key not in self.server.mutated_range_keys:
                next_offset = max(values) + 1 if values else 0
                self.server.bits[key].add(next_offset)
                self.server.mutated_range_keys.add(key)
            return reply
        raise RuntimeError(f"unknown source command {name.decode()}")

    def target(self, command, name):
        if name in self.server.deny_commands:
            raise RuntimeError(f"NOPERM this user has no permissions to run the '{name.decode().lower()}' command")
        key = command[1] if len(command) > 1 else b""
        if name == b"EXISTS":
            return 1 if key in self.server.target else 0
        if name == b"DEL":
            deleted = 0
            for item in command[1:]:
                if item in self.server.target:
                    deleted += 1
                    del self.server.target[item]
                    self.server.target_byte_len.pop(item, None)
                    self.server.target_expire_at_ms.pop(item, None)
            return deleted
        if name == b"SET":
            value = command[2]
            self.server.target[key] = {
                bit
                for byte_index, byte in enumerate(value)
                for bit_index in range(8)
                if byte & (1 << (7 - bit_index))
                for bit in [byte_index * 8 + bit_index]
            }
            self.server.target_byte_len[key] = len(value)
            self.server.target_expire_at_ms.pop(key, None)
            return "OK"
        if name == b"SETBIT":
            offset = int(command[2])
            value = int(command[3])
            bits = self.server.target.setdefault(key, set())
            old = 1 if offset in bits else 0
            self.server.target_byte_len[key] = max(
                self.target_byte_len(key),
                offset // 8 + 1,
            )
            if value:
                bits.add(offset)
            else:
                bits.discard(offset)
            return old
        if name == b"DUMP":
            bits = sorted(self.server.target[key])
            self.server.target_dump_counter += 1
            payload = b"fake-target-dump:%d" % self.server.target_dump_counter
            self.server.target_dump_payloads[payload] = (set(bits), self.target_byte_len(key))
            return payload
        if name == b"RESTORE":
            ttl = int(command[2])
            payload = command[3]
            if payload == migrate.EMPTY_NATIVE_BITMAP_PAYLOAD:
                bits, byte_len = set(), 0
            else:
                try:
                    bits, byte_len = self.server.target_dump_payloads[payload]
                except KeyError as exc:
                    raise RuntimeError("invalid target DUMP payload") from exc
            self.server.target[key] = set(bits)
            self.server.target_byte_len[key] = byte_len
            options = {part.upper() for part in command[4:]}
            if ttl > 0 and b"ABSTTL" in options:
                self.server.target_expire_at_ms[key] = ttl
            elif ttl > 0:
                self.server.target_expire_at_ms[key] = migrate.now_ms() + ttl
            else:
                self.server.target_expire_at_ms.pop(key, None)
            return "OK"
        if name == b"TYPE":
            return "bitmap" if key in self.server.target else "none"
        if name == b"BITCOUNT":
            return len(self.server.target[key])
        if name == b"BITPOS":
            bit = int(command[2])
            bits = self.server.target[key]
            if bit == 1:
                return min(bits) if bits else -1
            for offset in range(self.target_byte_len(key) * 8):
                if offset not in bits:
                    return offset
            return -1
        if name == b"GETBIT":
            return 1 if int(command[2]) in self.server.target.get(key, set()) else 0
        if name == b"PTTL":
            if key not in self.server.target:
                return -2
            expire_at = self.server.target_expire_at_ms.get(key)
            if expire_at is None:
                return -1
            return max(expire_at - migrate.now_ms(), 0)
        if name == b"RENAME":
            source, destination = command[1], command[2]
            source_byte_len = self.target_byte_len(source)
            source_expire_at = self.server.target_expire_at_ms.pop(source, None)
            self.server.target[destination] = self.server.target.pop(source)
            self.server.target_byte_len.pop(destination, None)
            self.server.target_expire_at_ms.pop(destination, None)
            self.server.target_byte_len[destination] = self.server.target_byte_len.pop(
                source,
                source_byte_len,
            )
            if source_expire_at is not None:
                self.server.target_expire_at_ms[destination] = source_expire_at
            return "OK"
        if name == b"RENAMENX":
            source, destination = command[1], command[2]
            if destination in self.server.target:
                return 0
            source_byte_len = self.target_byte_len(source)
            source_expire_at = self.server.target_expire_at_ms.pop(source, None)
            self.server.target[destination] = self.server.target.pop(source)
            self.server.target_byte_len[destination] = self.server.target_byte_len.pop(
                source,
                source_byte_len,
            )
            if source_expire_at is not None:
                self.server.target_expire_at_ms[destination] = source_expire_at
            return 1
        raise RuntimeError(f"unknown target command {name.decode()}")

    def target_byte_len(self, key):
        if key in self.server.target_byte_len:
            return self.server.target_byte_len[key]
        bits = self.server.target.get(key, set())
        return max(bits) // 8 + 1 if bits else 0


class ServerPair:
    def __init__(
        self,
        source_type="reroaring",
        bits=None,
        expire_at_ms=None,
        mutate_after_range=False,
        target_deny_commands=None,
    ):
        self.source = FakeRedisServer(
            "source",
            ("127.0.0.1", 0),
            FakeRedisHandler,
            source_type=source_type,
            bits=bits,
            expire_at_ms=expire_at_ms,
            mutate_after_range=mutate_after_range,
        )
        self.target = FakeRedisServer(
            "target",
            ("127.0.0.1", 0),
            FakeRedisHandler,
            deny_commands=target_deny_commands,
        )
        self.threads = [
            threading.Thread(target=self.source.serve_forever, daemon=True),
            threading.Thread(target=self.target.serve_forever, daemon=True),
        ]

    def __enter__(self):
        for thread in self.threads:
            thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.source.shutdown()
        self.target.shutdown()
        self.source.server_close()
        self.target.server_close()

    @property
    def source_port(self):
        return self.source.server_address[1]

    @property
    def target_port(self):
        return self.target.server_address[1]

    def args(self, manifest, *extra):
        return [
            "--source-host", "127.0.0.1",
            "--source-port", str(self.source_port),
            "--target-host", "127.0.0.1",
            "--target-port", str(self.target_port),
            "--manifest", str(manifest),
            *extra,
        ]


class RedisBitmapMigrateTests(unittest.TestCase):
    def run_migrator(self, args):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", ResourceWarning)
                rc = migrate.main(args)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_cluster_hash_tags_cover_every_slot(self):
        self.assertEqual(migrate.key_slot(b"foo"), 12182)
        self.assertEqual(migrate.key_slot(b"prefix{foo}{bar}"), 12182)
        self.assertEqual(migrate.key_slot(b"foo{}{bar}"), binascii.crc_hqx(b"foo{}{bar}", 0) % 16384)
        self.assertEqual(migrate.key_slot(b"foo{{bar}}zap"), migrate.key_slot(b"{bar"))
        for slot in range(16384):
            self.assertEqual(migrate.key_slot(b"tmp:" + migrate.slot_tags()[slot]), slot)

    def test_cluster_is_opt_in_and_limited_to_db_zero(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair() as servers:
            manifest = Path(tmp) / "manifest.json"
            for server in (servers.source, servers.target):
                server.enable_cluster()
                for flags, message in [
                    ([], f"{server.mode} cluster mode is enabled"),
                    (["--allow-cluster", "--db", "1"], "DB 0"),
                    (["--allow-cluster", "--all-dbs"], "DB 0"),
                ]:
                    rc, _, stderr = self.run_migrator(
                        servers.args(manifest, "--apply", "--assume-frozen", *flags)
                    )
                    self.assertEqual(rc, 1)
                    self.assertIn(message, stderr)
                    self.assertFalse(manifest.exists())
                server.replies.clear()
            self.assertFalse(any(c[0] == b"RESTORE" for c in servers.target.commands))
            rc, _, stderr = self.run_migrator(servers.args(manifest, "--allow-cluster", "--db", "2"))
            self.assertEqual(rc, 0, stderr)

    def test_denied_info_cluster_identifies_endpoint_before_writes(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair() as servers:
            manifest = Path(tmp) / "manifest.json"
            for server in (servers.source, servers.target):
                server.replies[b"INFO", b"cluster"] = RuntimeError("NOPERM cannot run INFO")
                rc, _, stderr = self.run_migrator(servers.args(manifest, "--apply", "--assume-frozen"))
                self.assertEqual(rc, 1)
                self.assertIn(f"{server.mode}: INFO cluster failed: NOPERM", stderr)
                self.assertFalse(manifest.exists())
                server.replies.clear()
            self.assertFalse(any(c[0] == b"RESTORE" for c in servers.target.commands))

    def test_cluster_rejects_missing_slots_and_resharding_before_writes(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair() as servers:
            manifest = Path(tmp) / "manifest.json"
            servers.source.enable_cluster()
            replies = servers.source.replies
            slots = replies[b"CLUSTER", b"SLOTS"]
            for command, value, message in [
                (b"SLOTS", slots[:1], "incomplete"),
                (b"SLOTS", slots + slots[:1], "overlapping"),
                (b"NODES", replies[b"CLUSTER", b"NODES"] + b" [100->-peer]", "slot migration"),
                (b"INFO", replies[b"CLUSTER", b"INFO"] + b"cluster_slot_migration_active_tasks:1", "slot migration"),
            ]:
                servers.source.enable_cluster()
                replies[b"CLUSTER", command] = value
                rc, _, stderr = self.run_migrator(
                    servers.args(manifest, "--allow-cluster", "--apply", "--assume-frozen")
                )
                self.assertEqual(rc, 1)
                self.assertIn(message, stderr)
                self.assertFalse(manifest.exists())
            self.assertFalse(any(c[0] == b"RESTORE" for c in servers.target.commands))

    def test_cluster_source_scans_primary_once_and_stops_on_redirect(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={b"foo": {1}, b"bar": {2}}) as servers:
            manifest = Path(tmp) / "manifest.json"
            servers.source.enable_cluster()
            args = servers.args(manifest, "--allow-cluster", "--apply", "--assume-frozen", "--keep-going")
            servers.source.replies[b"DUMP", b"foo"] = RuntimeError("MOVED 12182 127.0.0.1:7000")
            rc, _, stderr = self.run_migrator(args)
            self.assertEqual(rc, 1)
            self.assertIn("MOVED", stderr)
            self.assertEqual(servers.target.target, {})
            self.assertNotIn([b"EXISTS", b"bar"], servers.source.commands)
            self.assertEqual(sum(c[0] == b"SCAN" for c in servers.source.commands), 1)

            del servers.source.replies[b"DUMP", b"foo"]
            rc, _, stderr = self.run_migrator([*args, "--resume"])
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(servers.target.target, servers.source.bits)

    def test_cluster_rechecks_ownership_after_scan_before_copying(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair() as servers:
            servers.source.enable_cluster()

            class ReshardDuringScan(migrate.BitmapMigrator):
                def scan_keys(self, source):
                    yield from super().scan_keys(source)
                    slots = servers.source.replies[b"CLUSTER", b"SLOTS"]
                    slots[1][2] = [b"127.0.0.1", 7000, b"other-primary"]

            args = servers.args(Path(tmp) / "manifest.json", "--allow-cluster", "--apply", "--assume-frozen")
            with self.assertRaisesRegex(migrate.ClusterError, "slot ownership changed"):
                ReshardDuringScan(migrate.parse_args(args)).run()
            self.assertEqual(servers.target.target, {})
            self.assertNotIn([b"EXISTS", b"foo"], servers.source.commands)

    def test_cluster_target_binary_key_dry_run_and_resume(self):
        key = b"\xff}{}foo"
        dest = key + b":native"
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={key: {4, 12}}) as servers:
            servers.target.enable_cluster()
            manifest = Path(tmp) / "manifest.json"
            key_file = Path(tmp) / "keys.txt"
            key_file.write_bytes(key + b"\n")
            args = servers.args(manifest, "--allow-cluster", "--key-file", str(key_file), "--target-suffix", ":native")
            rc, _, stderr = self.run_migrator(args)
            self.assertEqual(rc, 0, stderr)
            self.assertTrue(all(c[0] in {b"PING", b"INFO", b"CLUSTER"} for c in servers.target.commands))
            plan = json.loads(manifest.read_text())
            entry = plan["entries"][0]
            for field in ("build_key", "temporary_key"):
                self.assertEqual(migrate.key_slot(entry[field].encode()), migrate.key_slot(dest))

            # Interrupt a frozen import before validation, then reuse the temp.
            temp = entry["temporary_key"].encode()
            servers.target.replies[b"TYPE", temp] = RuntimeError(f"MOVED {migrate.key_slot(temp)} 127.0.0.1:7000")
            apply_args = [*args, "--resume", "--apply", "--assume-frozen"]
            rc, _, stderr = self.run_migrator(apply_args)
            self.assertEqual(rc, 1)
            self.assertIn("MOVED", stderr)
            self.assertEqual(servers.target.target, {temp: {4, 12}})
            del servers.target.replies[b"TYPE", temp]
            rc, stdout, stderr = self.run_migrator(apply_args)
            self.assertEqual(rc, 0, stderr)
            self.assertIn("from temporary key", stdout)
            self.assertEqual(servers.target.target, {dest: {4, 12}})

    def test_cluster_frozen_retry_reexports_an_interrupted_live_copy(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={1, 2, 5}) as servers:
            servers.target.enable_cluster()
            manifest = Path(tmp) / "manifest.json"
            args = servers.args(manifest, "--allow-cluster", "--apply")
            servers.target.replies[b"EXISTS", b"foo"] = RuntimeError("MOVED 12182 127.0.0.1:7000")
            rc, _, stderr = self.run_migrator([*args, "--allow-live-copy"])
            self.assertEqual(rc, 1)
            self.assertIn("MOVED", stderr)
            self.assertEqual(json.loads(manifest.read_text())["entries"][0]["state"], "validated")

            # Change an interior bit while preserving cardinality and both bounds.
            del servers.target.replies[b"EXISTS", b"foo"]
            servers.source.bits[b"foo"] = {1, 3, 5}
            rc, _, stderr = self.run_migrator([*args, "--resume", "--assume-frozen"])
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(servers.target.target, servers.source.bits)
            entry = json.loads(manifest.read_text())["entries"][0]
            self.assertEqual(entry["full_diff_offsets"], [1, 3, 5])
            self.assertTrue(entry["source_writes_frozen"])

    def test_cluster_frozen_retry_preserves_destination_after_uncertain_commit(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={1, 2, 5}) as servers:
            servers.target.enable_cluster()
            manifest = Path(tmp) / "manifest.json"
            args = servers.args(manifest, "--allow-cluster", "--apply")
            rc, _, stderr = self.run_migrator([*args, "--allow-live-copy"])
            self.assertEqual(rc, 0, stderr)

            # The rename landed, but the client never recorded its success.
            data = json.loads(manifest.read_text())
            entry = data["entries"][0]
            entry["state"] = "committing"
            del entry["committed_at_ms"]
            manifest.write_text(json.dumps(data))
            servers.source.bits[b"foo"] = {1, 3, 5}
            rc, _, stderr = self.run_migrator([*args, "--resume", "--assume-frozen"])
            self.assertEqual(rc, 1)
            self.assertIn("destination key already exists", stderr)
            self.assertEqual(servers.target.target, {b"foo": {1, 2, 5}})

    def test_scanned_same_endpoint_apply_snapshots_keys_before_migrating(self):
        class DummyClient:
            def __init__(self, endpoint):
                self.endpoint = endpoint

            def with_db(self, db):
                return DummyClient(self.endpoint.with_db(db))

        class SnapshotMigrator(migrate.BitmapMigrator):
            def __init__(self):
                self.args = migrate.parse_args([
                    "--source-host", "127.0.0.1",
                    "--source-port", "6379",
                    "--target-host", "127.0.0.1",
                    "--target-port", "6379",
                    "--manifest", "unused.json",
                    "--apply",
                    "--assume-frozen",
                ])
                endpoint = migrate.RedisEndpoint("127.0.0.1", 6379, 0, None, None, 1.0, "dummy")
                self.source = DummyClient(endpoint)
                self.target = DummyClient(endpoint)
                self.summary = {
                    "scanned": 0,
                    "non_roaring": 0,
                    "planned": 0,
                    "migrated": 0,
                    "skipped": 0,
                    "failed": 0,
                    "resumed": 0,
                }
                self.events = []

            def iter_keys(self, source):
                for key in (b"foo", b"bar"):
                    self.events.append(("yield", key))
                    yield key

            def migrate_key(self, source, target, db, key):
                self.events.append(("migrate", key))

        migrator = SnapshotMigrator()
        migrator.migrate_db(0)

        self.assertEqual(migrator.summary["scanned"], 2)
        self.assertEqual(migrator.events, [
            ("yield", b"foo"),
            ("yield", b"bar"),
            ("migrate", b"foo"),
            ("migrate", b"bar"),
        ])

    def test_apply_migrates_reroaring_key(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={1, 2, 5, 100}) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--apply", "--assume-frozen", "--page-size", "2")
            )

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("MIGRATED db=0 key=foo count=4", stdout)
            self.assertEqual(stderr, "")
            self.assertEqual(servers.target.target[b"foo"], {1, 2, 5, 100})
            self.assertFalse(any(key.endswith(b":build") or key.endswith(b":tmp") for key in servers.target.target))

            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["state"], "committed")
            self.assertEqual(data["entries"][0]["cardinality"], 4)
            self.assertEqual(data["entries"][0]["validation"]["type"], "bitmap")

    def test_apply_migrates_sparse_reroaring_key_by_rank_range(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={100, 200}) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--apply", "--assume-frozen", "--page-size", "1")
            )

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("MIGRATED db=0 key=foo count=2", stdout)
            self.assertEqual(stderr, "")
            self.assertEqual(servers.target.target[b"foo"], {100, 200})

            range_commands = [
                command for command in servers.source.commands
                if command and command[0].upper() == b"R.RANGEINTARRAY"
            ]
            self.assertEqual(range_commands[0][2:], [b"0", b"0"])
            self.assertEqual(range_commands[1][2:], [b"1", b"1"])

    def test_apply_preserves_empty_source_as_empty_native_bitmap(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits=set()) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--apply", "--assume-frozen", "--page-size", "2")
            )

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("MIGRATED db=0 key=foo count=0", stdout)
            self.assertEqual(stderr, "")
            self.assertEqual(servers.target.target[b"foo"], set())
            self.assertEqual(servers.target.target_byte_len[b"foo"], 0)

            target = migrate.RedisClient(migrate.RedisEndpoint(
                "127.0.0.1",
                servers.target_port,
                0,
                None,
                None,
                1.0,
                "target",
            ))
            self.assertEqual(target.execute(["BITPOS", "foo", "0"]), -1)
            self.assertEqual(target.execute(["BITPOS", "foo", "1"]), -1)

            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["state"], "committed")
            self.assertEqual(data["entries"][0]["cardinality"], 0)
            self.assertEqual(data["entries"][0]["validation"]["bitpos_0"], -1)
            self.assertEqual(data["entries"][0]["validation"]["bitpos_1"], -1)

    def test_apply_restores_absolute_ttl(self):
        expire_at = migrate.now_ms() + 60000
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={7, 9}, expire_at_ms=expire_at) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--apply", "--assume-frozen")
            )

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("MIGRATED db=0 key=foo count=2", stdout)
            self.assertEqual(stderr, "")
            self.assertEqual(servers.target.target[b"foo"], {7, 9})
            self.assertEqual(servers.target.target_expire_at_ms[b"foo"], expire_at)

            restore_commands = [
                command for command in servers.target.commands
                if command and command[0].upper() == b"RESTORE"
                and command[1] != migrate.SEED_PROBE_KEY
            ]
            # The first RESTORE seeds the empty native build key; the second
            # installs the temporary key with the absolute TTL. The preflight
            # seed probe is filtered out above.
            self.assertEqual(len(restore_commands), 2)
            self.assertEqual(restore_commands[0][3], migrate.EMPTY_NATIVE_BITMAP_PAYLOAD)
            self.assertEqual(restore_commands[1][2], str(expire_at).encode())
            self.assertIn(b"ABSTTL", [part.upper() for part in restore_commands[1]])

            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["expire_at_ms"], expire_at)
            self.assertGreater(data["entries"][0]["validation"]["ttl_ms"], 0)

    def test_dry_run_records_plan_without_target_writes(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={3, 9}) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, stdout, stderr = self.run_migrator(servers.args(manifest, "--key", "foo"))

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("DRY-RUN db=0 key=foo type=reroaring count=2", stdout)
            self.assertEqual(stderr, "")
            self.assertEqual(servers.target.target, {})

            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["state"], "dry_run")
            self.assertEqual(data["entries"][0]["cardinality"], 2)

    def test_apply_uses_requested_db_for_source_and_target(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={3, 9}) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--db", "2", "--key", "foo", "--apply", "--assume-frozen")
            )

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("MIGRATED db=2 key=foo count=2", stdout)
            self.assertEqual(stderr, "")
            self.assertEqual(servers.target.target[b"foo"], {3, 9})
            self.assertIn([b"SELECT", b"2"], servers.source.commands)
            self.assertIn([b"SELECT", b"2"], servers.target.commands)

            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["db"], 2)

    def test_preflight_probe_runs_in_the_requested_db(self):
        """The seed probe must not write to a database the run was not given."""
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={3, 9}) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, _stdout, stderr = self.run_migrator(
                servers.args(manifest, "--db", "2", "--key", "foo", "--apply", "--assume-frozen")
            )

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertEqual(stderr, "")

            # Every probe command must come after the SELECT that puts the
            # connection in db 2, never on the default db 0 connection.
            probe_positions = [
                index for index, command in enumerate(servers.target.commands)
                if len(command) > 1 and command[1] == migrate.SEED_PROBE_KEY
            ]
            self.assertTrue(probe_positions, "the preflight probe did not run")
            select_positions = [
                index for index, command in enumerate(servers.target.commands)
                if command[:2] == [b"SELECT", b"2"]
            ]
            self.assertTrue(
                select_positions,
                "the preflight probe ran on the default db instead of db 2",
            )
            self.assertGreater(min(probe_positions), min(select_positions))

    def test_preflight_fails_when_it_cannot_delete_its_probe_key(self):
        """Report cleanup errors even though Redis will expire the probe."""
        with tempfile.TemporaryDirectory() as tmp, ServerPair(
            bits={3, 9}, target_deny_commands=["DEL"]
        ) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--key", "foo", "--apply", "--assume-frozen")
            )

            self.assertEqual(rc, 1)
            self.assertEqual(stdout, "")
            self.assertIn("could not delete its probe key", stderr)
            self.assertIn("NOPERM", stderr)
            self.assertIn(migrate.SEED_PROBE_KEY, servers.target.target_expire_at_ms)
            # Preflight aborted, so nothing was migrated.
            self.assertNotIn(b"foo", servers.target.target)

    def test_key_file_accepts_binary_key_names(self):
        key = b"bitmap:\xff native"
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={key: {4, 12}}) as servers:
            manifest = Path(tmp) / "manifest.json"
            key_file = Path(tmp) / "keys.txt"
            key_file.write_bytes(key + b"\n")
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--key-file", str(key_file), "--apply", "--assume-frozen")
            )

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("count=2", stdout)
            self.assertEqual(stderr, "")
            self.assertEqual(servers.target.target[key], {4, 12})

            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["key_b64"], migrate.key_to_b64(key))
            self.assertEqual(data["entries"][0]["destination_key_b64"], migrate.key_to_b64(key))

    def test_roaring64_above_cap_fails_by_default(self):
        wide = migrate.NATIVE_V1_MAX_BIT + 1
        with tempfile.TemporaryDirectory() as tmp, ServerPair(source_type="roaring64", bits={wide}) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, stdout, stderr = self.run_migrator(servers.args(manifest, "--source-type", "auto"))

            self.assertEqual(rc, 1)
            self.assertEqual(stdout, "")
            self.assertIn("FAILED db=0 key=foo", stderr)
            self.assertIn("exceeds v1 native bitmap cap", stderr)
            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["state"], "failed")
            self.assertIn(str(wide), data["entries"][0]["error"])

    def test_roaring64_above_cap_keep_going_counts_failure(self):
        wide = migrate.NATIVE_V1_MAX_BIT + 1
        with tempfile.TemporaryDirectory() as tmp, ServerPair(source_type="roaring64", bits={wide}) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--source-type", "auto", "--keep-going")
            )

            self.assertEqual(rc, 1)
            self.assertIn("failed=1", stdout)
            self.assertIn("FAILED db=0 key=foo", stderr)
            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["state"], "failed")

    def test_roaring64_above_cap_can_skip_loudly(self):
        wide = migrate.NATIVE_V1_MAX_BIT + 1
        with tempfile.TemporaryDirectory() as tmp, ServerPair(source_type="roaring64", bits={wide}) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, stdout, stderr = self.run_migrator(servers.args(manifest, "--cap-policy", "skip"))

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("skipped=1", stdout)
            self.assertIn("SKIP db=0 key=foo", stderr)
            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["state"], "skipped")
            self.assertEqual(data["entries"][0]["cap_policy"], "skip")
            self.assertIn(str(wide), data["entries"][0]["error"])

    def test_apply_without_replace_preserves_existing_destination_and_fails(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={1, 2, 5}) as servers:
            manifest = Path(tmp) / "manifest.json"
            servers.target.target[b"foo"] = {77}
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--apply", "--assume-frozen")
            )

            self.assertEqual(rc, 1)
            self.assertEqual(stdout, "")
            self.assertIn("FAILED db=0 key=foo", stderr)
            self.assertIn("destination key already exists", stderr)
            self.assertEqual(servers.target.target[b"foo"], {77})
            self.assertFalse(any(key.endswith(b":build") or key.endswith(b":tmp") for key in servers.target.target))

            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["state"], "failed")
            self.assertEqual(data["entries"][0]["overwrite_policy"], "no-overwrite")
            self.assertIn("destination key already exists", data["entries"][0]["error"])

    def test_apply_replace_overwrites_existing_destination(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={1, 2, 5}) as servers:
            manifest = Path(tmp) / "manifest.json"
            servers.target.target[b"foo"] = {77}
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--apply", "--assume-frozen", "--replace")
            )

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("MIGRATED db=0 key=foo count=3", stdout)
            self.assertEqual(stderr, "")
            self.assertEqual(servers.target.target[b"foo"], {1, 2, 5})

            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["state"], "committed")
            self.assertEqual(data["entries"][0]["overwrite_policy"], "replace")

    def test_source_cardinality_change_during_export_fails(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={1, 2, 5, 100}, mutate_after_range=True) as servers:
            manifest = Path(tmp) / "manifest.json"
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--apply", "--assume-frozen", "--page-size", "2")
            )

            self.assertEqual(rc, 1)
            self.assertEqual(stdout, "")
            self.assertIn("source cardinality changed during export", stderr)
            self.assertNotIn(b"foo", servers.target.target)

            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["state"], "failed")
            self.assertIn("source cardinality changed during export", data["entries"][0]["error"])

    def test_resume_imported_temp_key_commits_without_reexport(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={1, 2, 5, 100}) as servers:
            manifest = Path(tmp) / "manifest.json"
            key = b"foo"
            entry_id = "db0:" + hashlib.sha256(key).hexdigest()
            digest = hashlib.sha256(b"0:" + key).hexdigest().encode("ascii")
            temp_key = b"__redis-bitmap-migrate:" + digest + b":tmp"
            servers.target.target[temp_key] = {1, 2, 5, 100}

            manifest.write_text(json.dumps({
                "version": migrate.MANIFEST_VERSION,
                "created_at_ms": 1,
                "updated_at_ms": 1,
                "tool": "redis-bitmap-migrate",
                "options": {},
                "entries": [{
                    "id": entry_id,
                    "state": "imported",
                    "db": 0,
                    "key": "foo",
                    "key_b64": "Zm9v",
                    "sample_offsets": [1, 100],
                    "full_diff_offsets": [1, 2, 5, 100],
                }],
            }))

            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--resume", "--apply", "--assume-frozen")
            )

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("RESUMED db=0 key=foo from temporary key", stdout)
            self.assertEqual(stderr, "")
            self.assertEqual(servers.target.target[b"foo"], {1, 2, 5, 100})
            self.assertNotIn(temp_key, servers.target.target)
            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["state"], "committed")

    def test_resume_frozen_pass_refreshes_committed_live_copy(self):
        with tempfile.TemporaryDirectory() as tmp, ServerPair(bits={100, 200}) as servers:
            manifest = Path(tmp) / "manifest.json"

            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--apply", "--allow-live-copy", "--page-size", "100")
            )
            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("MIGRATED db=0 key=foo count=2", stdout)
            self.assertEqual(stderr, "")
            self.assertEqual(servers.target.target[b"foo"], {100, 200})

            servers.source.bits[b"foo"].add(300)
            rc, stdout, stderr = self.run_migrator(
                servers.args(manifest, "--resume", "--apply", "--assume-frozen", "--page-size", "100")
            )

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("MIGRATED db=0 key=foo count=3", stdout)
            self.assertEqual(stderr, "")
            self.assertEqual(servers.target.target[b"foo"], {100, 200, 300})
            data = json.loads(manifest.read_text())
            self.assertEqual(data["entries"][0]["state"], "committed")
            self.assertTrue(data["entries"][0]["source_writes_frozen"])


# Ports handed out so far. Binding port 0 and closing the socket reserves
# nothing, so without this two calls can legitimately return the same port and
# the second server fails to bind.
_HANDED_OUT_PORTS: set[int] = set()


def free_tcp_port(cluster=False):
    for _ in range(50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port in _HANDED_OUT_PORTS:
            continue
        if cluster:
            # Redis 6.2 also listens on port + 10000 for the cluster bus.
            bus_port = port + 10000
            if bus_port > 65535 or bus_port in _HANDED_OUT_PORTS:
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as bus:
                try:
                    bus.bind(("127.0.0.1", bus_port))
                except OSError:
                    continue
            _HANDED_OUT_PORTS.add(bus_port)
        _HANDED_OUT_PORTS.add(port)
        return port
    raise RuntimeError("could not find an unused TCP port")


def redis_roaring_server_path():
    return Path(os.environ.get("REDIS_ROARING_SERVER", REPO_ROOT / "deps" / "redis" / "src" / "redis-server"))


def native_redis_server_path():
    raw = os.environ.get("REDIS_NATIVE_SERVER") or os.environ.get("REDIS_SERVER")
    return Path(raw) if raw else None


def redis_roaring_module_path():
    raw = os.environ.get("REDIS_ROARING_MODULE")
    if raw:
        return Path(raw)
    return REPO_ROOT / "build" / "libredis-roaring.so"


def env_truthy(name):
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def croaring_realdata_dir():
    return Path(os.environ.get("REDIS_CROARING_REALDATA_DIR", REPO_ROOT.parent / "croaring-realdata"))


def parse_realdata_text(text, max_values):
    bits = []
    for match in INTEGER_RE.finditer(text):
        bits.append(int(match.group(0)))
        if len(bits) >= max_values:
            break
    return bits


def load_census1881_realdata_bits(max_values=4096, min_values=128):
    realdata_path = croaring_realdata_dir()
    candidates = []
    if realdata_path.is_file():
        candidates.append(realdata_path)
    elif realdata_path.is_dir():
        archive = realdata_path / "census1881.zip"
        if archive.is_file():
            candidates.append(archive)
        candidates.extend(
            path for path in sorted(realdata_path.rglob("*"))
            if path.is_file() and "census1881" in str(path).lower()
        )

    if not candidates and env_truthy("REDIS_DOWNLOAD_CROARING_REALDATA"):
        realdata_path.mkdir(parents=True, exist_ok=True)
        archive = realdata_path / "census1881.zip"
        if not archive.exists():
            urlretrieve(f"{REALDATA_BASE_URL}/census1881.zip", archive)
        candidates.append(archive)

    merged_bits = set()
    sources = []
    for path in candidates:
        if path.suffix.lower() == ".zip":
            with ZipFile(path) as zf:
                for member in sorted(name for name in zf.namelist() if not name.endswith("/")):
                    with zf.open(member) as fp:
                        text = fp.read().decode("utf-8", "replace")
                    parsed = parse_realdata_text(text, max_values)
                    if parsed:
                        merged_bits.update(parsed)
                        sources.append(f"{path.name}:{member}")
                    if len(merged_bits) >= max_values:
                        break
        elif path.suffix.lower() in {"", ".txt", ".csv"}:
            parsed = parse_realdata_text(path.read_text(encoding="utf-8", errors="replace"), max_values)
            if parsed:
                merged_bits.update(parsed)
                sources.append(str(path))
        if len(merged_bits) >= max_values:
            break

    if len(merged_bits) >= min_values:
        return sorted(merged_bits)[:max_values], ",".join(sources[:4])

    raise unittest.SkipTest(
        "CRoaring census1881 realdata not found; set REDIS_CROARING_REALDATA_DIR "
        "or REDIS_DOWNLOAD_CROARING_REALDATA=1"
    )


def real_redis_client(port, name):
    return migrate.RedisClient(migrate.RedisEndpoint(
        "127.0.0.1",
        port,
        0,
        None,
        None,
        2.0,
        name,
    ))


class RedisProcess:
    def __init__(self, server_path, port, data_dir, module_path=None, cluster=False):
        self.server_path = Path(server_path)
        self.port = port
        self.data_dir = Path(data_dir)
        self.module_path = Path(module_path) if module_path is not None else None
        self.cluster = cluster
        self.proc = None

    def __enter__(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        args = [
            str(self.server_path),
            "--port", str(self.port),
            "--bind", "127.0.0.1",
            "--protected-mode", "no",
            "--save", "",
            "--appendonly", "no",
            "--dir", str(self.data_dir),
            "--dbfilename", "dump.rdb",
            "--loglevel", "warning",
        ]
        if self.cluster:
            args.extend(["--cluster-enabled", "yes", "--cluster-announce-ip", "127.0.0.1"])
            if self.module_path is None:
                # Redis 8.12 requires explicit opt-in for the non-TLS bus
                # on these loopback-only test nodes. Older sources lack it.
                args.extend(["--cluster-bus-port-protected-mode", "no"])
        if self.module_path is not None:
            args.extend(["--loadmodule", str(self.module_path)])
        self.proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.wait_ready()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None:
                try:
                    real_redis_client(self.port, "shutdown").execute(["SHUTDOWN", "NOSAVE"])
                except Exception:
                    pass
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=5)
        finally:
            if self.proc.stdout is not None:
                self.proc.stdout.close()

    def wait_ready(self):
        client = real_redis_client(self.port, "redis-server")
        deadline = time.time() + 10
        last_error = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"redis-server exited early:\n{self.output()}")
            try:
                if client.execute(["PING"]) == "PONG":
                    return
            except Exception as exc:
                last_error = exc
                time.sleep(0.05)
        raise RuntimeError(f"redis-server did not start: {last_error}")

    def output(self):
        if self.proc is None or self.proc.stdout is None:
            return ""
        if self.proc.poll() is None:
            return ""
        return self.proc.stdout.read()


class RealRedisRoaringMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source_server_path = redis_roaring_server_path()
        cls.target_server_path = native_redis_server_path()
        cls.module_path = redis_roaring_module_path()
        missing = []
        if cls.target_server_path is None:
            missing.append("REDIS_NATIVE_SERVER is required for real native-bitmap target tests")
        elif not cls.target_server_path.is_file():
            missing.append(f"REDIS_NATIVE_SERVER not found: {cls.target_server_path}")
        if not cls.source_server_path.is_file():
            missing.append(f"REDIS_ROARING_SERVER not found: {cls.source_server_path}")
        if not cls.module_path.is_file():
            missing.append(f"REDIS_ROARING_MODULE not found: {cls.module_path}")
        if missing:
            raise unittest.SkipTest("; ".join(missing))

    def run_migrator(self, args):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", ResourceWarning)
                rc = migrate.main(args)
        return rc, stdout.getvalue(), stderr.getvalue()

    def start_pair(self, tmp):
        source_port = free_tcp_port()
        target_port = free_tcp_port()
        source = RedisProcess(
            self.source_server_path,
            source_port,
            Path(tmp) / "source",
            self.module_path,
        )
        target = RedisProcess(self.target_server_path, target_port, Path(tmp) / "target")
        return source, target, source_port, target_port

    def start_cluster(self, stack, server_path, data_dir, split, module_path=None):
        nodes = []
        for index, slots in enumerate((range(split), range(split, 16384))):
            port = free_tcp_port(cluster=True)
            stack.enter_context(RedisProcess(
                server_path, port, data_dir / str(index), module_path, cluster=True
            ))
            client = real_redis_client(port, f"{data_dir.name}-{index}")
            client.execute(["CLUSTER", "SET-CONFIG-EPOCH", index + 1])
            client.execute(["CLUSTER", "ADDSLOTS", *slots])
            nodes.append(client)
        nodes[0].execute(["CLUSTER", "MEET", "127.0.0.1", nodes[1].endpoint.port])
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if all(b"cluster_state:ok" in node.execute(["CLUSTER", "INFO"]) for node in nodes):
                return nodes
            time.sleep(0.1)
        self.fail(f"cluster did not converge: {[node.execute(['CLUSTER', 'NODES']) for node in nodes]}")

    def migrator_args(self, source_port, target_port, manifest, key, *extra):
        return [
            "--source-host", "127.0.0.1",
            "--source-port", str(source_port),
            "--target-host", "127.0.0.1",
            "--target-port", str(target_port),
            "--manifest", str(manifest),
            "--key", key,
            "--apply",
            "--assume-frozen",
            "--page-size", "2",
            "--socket-timeout", "2",
            *extra,
        ]

    def migrator_scan_args(self, source_port, target_port, manifest, *extra):
        return [
            "--source-host", "127.0.0.1",
            "--source-port", str(source_port),
            "--target-host", "127.0.0.1",
            "--target-port", str(target_port),
            "--manifest", str(manifest),
            "--socket-timeout", "2",
            *extra,
        ]

    def assert_native_bits(self, client, key, set_bits, clear_bits, expected_count=None):
        self.assertEqual(migrate.decode_text(client.execute(["TYPE", key])), "bitmap")
        self.assertEqual(client.execute(["OBJECT", "ENCODING", key]), b"bitmap-roaring")
        if expected_count is None:
            expected_count = len(set_bits)
        self.assertEqual(client.execute(["BITCOUNT", key]), expected_count)
        for bit in set_bits:
            self.assertEqual(client.execute(["GETBIT", key, str(bit)]), 1)
        for bit in clear_bits:
            self.assertEqual(client.execute(["GETBIT", key, str(bit)]), 0)

    def assert_native_dataset(self, client, key, bits):
        self.assertGreater(len(bits), 0)
        probe_bits = bits[:4] + bits[len(bits) // 2:len(bits) // 2 + 4] + bits[-4:]
        self.assert_native_bits(
            client,
            key,
            probe_bits,
            self.clear_bit_samples(bits),
            expected_count=len(bits),
        )
        self.assertEqual(client.execute(["BITPOS", key, "1"]), bits[0])
        self.assertEqual(client.execute(["GETBIT", key, str(bits[-1])]), 1)

    def seed_roaring_int_array(self, client, command_prefix, key, bits, chunk_size=512):
        client.execute(["DEL", key])
        for index in range(0, len(bits), chunk_size):
            chunk = bits[index:index + chunk_size]
            command = f"{command_prefix}.SETINTARRAY" if index == 0 else f"{command_prefix}.APPENDINTARRAY"
            client.execute([command, key, *chunk])

    def seed_reroaring_int_array(self, client, key, bits, chunk_size=512):
        self.seed_roaring_int_array(client, "R", key, bits, chunk_size)

    def seed_roaring64_int_array(self, client, key, bits, chunk_size=512):
        self.seed_roaring_int_array(client, "R64", key, bits, chunk_size)

    def clear_bit_samples(self, bits, limit=8):
        present = set(bits)
        samples = []
        candidate = 0
        while len(samples) < limit:
            if candidate not in present:
                samples.append(candidate)
            candidate += 1
        return samples

    def test_real_cluster_scans_both_primaries_and_routes_prefixed_destinations(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            path = Path(tmp)
            source = self.start_cluster(stack, self.source_server_path, path / "source", 8192, self.module_path)
            target = self.start_cluster(stack, self.target_server_path, path / "target", 6144)
            # Prefixing moves both keys across primaries. The destination slot
            # for native:roaring also has a different owner in the two layouts.
            source[0].execute(["R.SETINTARRAY", "roaring", 1, 63, 512])  # slot 5015
            source[1].execute(["R64.SETINTARRAY", "roaring64", 8, 65537])  # slot 12630

            rc, stdout, stderr = self.run_migrator(self.migrator_scan_args(
                source[0].endpoint.port, target[0].endpoint.port, path / "manifest.json",
                "--apply", "--assume-frozen", "--allow-cluster", "--target-prefix", "native:",
                "--page-size", "2",
            ))

            self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
            self.assertIn("migrated=2", stdout)
            self.assert_native_bits(target[1], "native:roaring", [1, 63, 512], [0, 62])  # slot 7755
            self.assert_native_bits(target[0], "native:roaring64", [8, 65537], [7, 9])  # slot 5731
            for node in target:
                self.assertEqual(node.execute(["DBSIZE"]), 1)

            # Explicit keys bypass SCAN and must also route away from the seeds.
            source[1].execute(["R64.SETBIT", "roaring64", 42, 1])
            rc, _, stderr = self.run_migrator(self.migrator_args(
                source[0].endpoint.port, target[1].endpoint.port, path / "replace.json", "roaring64",
                "--allow-cluster", "--target-prefix", "native:", "--replace",
            ))
            self.assertEqual(rc, 0, stderr)
            self.assert_native_bits(target[0], "native:roaring64", [8, 42, 65537], [7, 9])

    def test_real_reroaring_migration_preserves_bits_and_ttl(self):
        bits = {1, 2, 5, 100, 65536}
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            source_proc, target_proc, source_port, target_port = self.start_pair(tmp)
            with source_proc, target_proc:
                source = real_redis_client(source_port, "source")
                target = real_redis_client(target_port, "target")
                for bit in sorted(bits):
                    source.execute(["R.SETBIT", "foo", str(bit), "1"])
                source_expire_at = migrate.now_ms() + 60_000
                source.execute(["PEXPIREAT", "foo", source_expire_at])

                rc, stdout, stderr = self.run_migrator(
                    self.migrator_args(source_port, target_port, manifest, "foo")
                )

                self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
                self.assertIn("MIGRATED db=0 key=foo count=5", stdout)
                self.assertEqual(stderr, "")
                self.assert_native_bits(target, "foo", bits, {0, 3, 99, 65535})
                target_expire_at = target.execute(["PEXPIRETIME", "foo"])
                # Redis 6.2 approximates the absolute deadline using PTTL.
                self.assertAlmostEqual(target_expire_at, source_expire_at, delta=1_000)

            data = json.loads(manifest.read_text())
            entry = data["entries"][0]
            self.assertEqual(entry["state"], "committed")
            self.assertEqual(entry["source_type"], "reroaring")
            self.assertEqual(entry["cardinality"], len(bits))
            self.assertEqual(entry["expire_at_ms"], target_expire_at)
            self.assertGreater(entry["validation"]["ttl_ms"], 0)

    def test_real_dry_run_then_apply_at_migrator_offset_limit(self):
        max_offset = 4_294_967_295
        with tempfile.TemporaryDirectory() as tmp:
            dry_run_manifest = Path(tmp) / "dry-run.json"
            apply_manifest = Path(tmp) / "apply.json"
            source_proc, target_proc, source_port, target_port = self.start_pair(tmp)
            with source_proc, target_proc:
                source = real_redis_client(source_port, "source")
                target = real_redis_client(target_port, "target")
                source.execute(["R.SETBIT", "empty", 0, 0])
                source.execute(["R.SETINTARRAY", "edge", 1, 65, max_offset])
                source.execute(["R64.SETBIT", "edge64", max_offset, 1])
                source.execute(["R64.SETBIT", "above-cap", max_offset + 1, 1])
                source.execute(["SET", "other", "source-only"])

                rc, stdout, stderr = self.run_migrator(
                    self.migrator_scan_args(
                        source_port, target_port, dry_run_manifest, "--cap-policy", "skip"
                    )
                )
                self.assertEqual(rc, 0, f"dry run failed:\n{stderr}")
                self.assertIn("planned=3", stdout)
                self.assertIn("SKIP db=0 key=above-cap", stderr)
                self.assertEqual(target.execute(["DBSIZE"]), 0)

                rc, stdout, stderr = self.run_migrator(
                    self.migrator_scan_args(
                        source_port, target_port, apply_manifest,
                        "--cap-policy", "skip", "--apply", "--assume-frozen",
                    )
                )
                self.assertEqual(rc, 0, f"apply failed:\n{stderr}")
                self.assertIn("migrated=3", stdout)
                self.assertIn("SKIP db=0 key=above-cap", stderr)
                self.assertEqual(target.execute(["DBSIZE"]), 3)
                self.assertEqual(target.execute(["EXISTS", "above-cap", "other"]), 0)
                self.assertEqual(source.execute(["TYPE", "edge"]), "reroaring")
                self.assertEqual(source.execute(["TYPE", "edge64"]), "roaring64")

                self.assert_native_bits(target, "empty", [], [0])
                self.assertEqual(target.execute(["BITPOS", "empty", 0]), -1)
                self.assertEqual(target.execute(["BITRANGEINTARRAY", "empty", 0, -1, "BIT"]), [])
                self.assert_native_bits(target, "edge", [1, 65, max_offset], [0, 66])
                self.assert_native_bits(target, "edge64", [max_offset], [0, max_offset - 1])

                page = target.execute(["BITRANGEINTARRAY", "edge", 0, -1, "BIT", "LIMIT", 2])
                self.assertEqual(page, [1, 65])
                self.assertEqual(
                    target.execute(["BITRANGEINTARRAY", "edge", page[-1] + 1, -1, "BIT", "LIMIT", 2]),
                    [max_offset],
                )

            for manifest, state in [(dry_run_manifest, "dry_run"), (apply_manifest, "committed")]:
                with self.subTest(manifest=manifest.name):
                    entries = json.loads(manifest.read_text())["entries"]
                    self.assertEqual(
                        {entry["key"]: entry["state"] for entry in entries},
                        {"empty": state, "edge": state, "edge64": state, "above-cap": "skipped"},
                    )

    def test_real_roaring64_above_cap_fails_without_writing_destination(self):
        key = "above-cap"
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            source_proc, target_proc, source_port, target_port = self.start_pair(tmp)
            with source_proc, target_proc:
                source = real_redis_client(source_port, "source")
                target = real_redis_client(target_port, "target")
                source.execute(["R64.SETBIT", key, 4_294_967_296, 1])

                rc, _, stderr = self.run_migrator(
                    self.migrator_args(source_port, target_port, manifest, key)
                )

                self.assertEqual(rc, 1)
                self.assertIn("source max offset 4294967296 exceeds v1 native bitmap cap", stderr)
                self.assertEqual(target.execute(["DBSIZE"]), 0)

            entry = json.loads(manifest.read_text())["entries"][0]
            self.assertEqual(entry["state"], "failed")

    def test_real_stale_seed_payload_fails_preflight_with_actionable_error(self):
        """A seed payload the target rejects must fail once, not per key."""
        stale_payload = bytes.fromhex("1d00000f000000000000000000")
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            source_proc, target_proc, source_port, target_port = self.start_pair(tmp)
            with source_proc, target_proc:
                source = real_redis_client(source_port, "source")
                target = real_redis_client(target_port, "target")
                source.execute(["R.SETBIT", "foo", "5", "1"])

                original = migrate.EMPTY_NATIVE_BITMAP_PAYLOAD
                migrate.EMPTY_NATIVE_BITMAP_PAYLOAD = stale_payload
                try:
                    rc, stdout, stderr = self.run_migrator(
                        self.migrator_args(source_port, target_port, manifest, "foo")
                    )
                finally:
                    migrate.EMPTY_NATIVE_BITMAP_PAYLOAD = original

                self.assertEqual(rc, 1)
                self.assertEqual(stdout, "")
                self.assertIn("rejected the empty native bitmap seed payload", stderr)
                self.assertIn("EMPTY_NATIVE_BITMAP_PAYLOAD", stderr)
                # The run stops in preflight, before touching any key.
                self.assertNotIn("FAILED db=0 key=foo", stderr)
                self.assertEqual(target.execute(["EXISTS", "foo"]), 0)
                self.assertEqual(
                    target.execute(["EXISTS", migrate.SEED_PROBE_KEY.decode()]), 0
                )

    def test_real_existing_probe_key_aborts_preflight_without_touching_it(self):
        """Preflight must never clobber a target key that shares the probe name."""
        probe_key = migrate.SEED_PROBE_KEY.decode()
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            source_proc, target_proc, source_port, target_port = self.start_pair(tmp)
            with source_proc, target_proc:
                source = real_redis_client(source_port, "source")
                target = real_redis_client(target_port, "target")
                source.execute(["R.SETBIT", "foo", "5", "1"])
                target.execute(["SET", probe_key, "user data"])

                rc, stdout, stderr = self.run_migrator(
                    self.migrator_args(source_port, target_port, manifest, "foo")
                )

                self.assertEqual(rc, 1)
                self.assertEqual(stdout, "")
                self.assertIn("already exists on the target", stderr)
                # The pre-existing key is untouched, not restored over and deleted.
                self.assertEqual(target.execute(["EXISTS", probe_key]), 1)
                self.assertEqual(target.execute(["GET", probe_key]), b"user data")

    def test_real_reroaring_rdb_snapshot_migrates_to_native_rdb(self):
        key = "snapshot:reroaring"
        bits = sorted({0, 7, 63, 64, 511, 4096, 65535})
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest = tmp_path / "manifest.json"
            source_data = tmp_path / "source"
            target_data = tmp_path / "target"

            seed_port = free_tcp_port()
            with RedisProcess(self.source_server_path, seed_port, source_data, self.module_path):
                source = real_redis_client(seed_port, "source-seed")
                self.seed_reroaring_int_array(source, key, bits, chunk_size=3)
                self.assertEqual(source.execute(["R.BITCOUNT", key]), len(bits))
                self.assertIsInstance(source.execute(["DUMP", key]), bytes)
                self.assertEqual(source.execute(["SAVE"]), "OK")
                self.assertTrue((source_data / "dump.rdb").is_file())

            source_port = free_tcp_port()
            target_port = free_tcp_port()
            source_proc = RedisProcess(self.source_server_path, source_port, source_data, self.module_path)
            target_proc = RedisProcess(self.target_server_path, target_port, target_data)
            with source_proc, target_proc:
                source = real_redis_client(source_port, "source-rdb")
                target = real_redis_client(target_port, "target")
                self.assertEqual(source.execute(["R.BITCOUNT", key]), len(bits))

                rc, stdout, stderr = self.run_migrator(
                    self.migrator_args(
                        source_port,
                        target_port,
                        manifest,
                        key,
                        "--page-size", "64",
                        "--pipeline-size", "4",
                    )
                )

                self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
                self.assertIn(f"MIGRATED db=0 key={key} count={len(bits)}", stdout)
                self.assertEqual(stderr, "")
                self.assert_native_dataset(target, key, bits)
                self.assertEqual(target.execute(["SAVE"]), "OK")
                self.assertTrue((target_data / "dump.rdb").is_file())

            reload_port = free_tcp_port()
            with RedisProcess(self.target_server_path, reload_port, target_data):
                reloaded = real_redis_client(reload_port, "target-reload")
                self.assert_native_dataset(reloaded, key, bits)

            data = json.loads(manifest.read_text())
            entry = data["entries"][0]
            self.assertEqual(entry["state"], "committed")
            self.assertEqual(entry["source_type"], "reroaring")
            self.assertEqual(entry["cardinality"], len(bits))
            self.assertTrue(entry["source_hash"].startswith("sha256:"))
            self.assertEqual(entry["validation"]["type"], "bitmap")
            self.assertEqual(entry["validation"]["cardinality"], len(bits))

    def test_real_roaring64_migration_preserves_in_cap_bits(self):
        bits = {0, 63, 4096, 131072}
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            source_proc, target_proc, source_port, target_port = self.start_pair(tmp)
            with source_proc, target_proc:
                source = real_redis_client(source_port, "source")
                target = real_redis_client(target_port, "target")
                for bit in sorted(bits):
                    source.execute(["R64.SETBIT", "wide", str(bit), "1"])

                rc, stdout, stderr = self.run_migrator(
                    self.migrator_args(source_port, target_port, manifest, "wide")
                )

                self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
                self.assertIn("MIGRATED db=0 key=wide count=4", stdout)
                self.assertEqual(stderr, "")
                self.assert_native_bits(target, "wide", bits, {1, 64, 4097})

            data = json.loads(manifest.read_text())
            entry = data["entries"][0]
            self.assertEqual(entry["state"], "committed")
            self.assertEqual(entry["source_type"], "roaring64")
            self.assertEqual(entry["cardinality"], len(bits))

    def test_real_croaring_census1881_reroaring_migration_preserves_dataset(self):
        bits, source_name = load_census1881_realdata_bits()
        self.assertGreater(len(bits), 100)
        self.assertLessEqual(max(bits), 0xFFFFFFFF)

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            source_proc, target_proc, source_port, target_port = self.start_pair(tmp)
            with source_proc, target_proc:
                source = real_redis_client(source_port, "source")
                target = real_redis_client(target_port, "target")
                self.seed_reroaring_int_array(source, "census1881", bits)
                self.assertEqual(source.execute(["R.BITCOUNT", "census1881"]), len(bits))

                rc, stdout, stderr = self.run_migrator(
                    self.migrator_args(
                        source_port,
                        target_port,
                        manifest,
                        "census1881",
                        "--page-size", "256",
                        "--pipeline-size", "256",
                    )
                )

                self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
                self.assertIn(f"MIGRATED db=0 key=census1881 count={len(bits)}", stdout)
                self.assertEqual(stderr, "")
                self.assert_native_dataset(target, "census1881", bits)

            data = json.loads(manifest.read_text())
            entry = data["entries"][0]
            self.assertEqual(entry["state"], "committed")
            self.assertEqual(entry["source_type"], "reroaring")
            self.assertEqual(entry["cardinality"], len(bits))
            self.assertEqual(entry["validation"]["cardinality"], len(bits))
            self.assertIn("census1881", source_name)

    def test_real_croaring_census1881_scan_migrates_multiple_prefixed_keys(self):
        bits, source_name = load_census1881_realdata_bits(max_values=768, min_values=256)
        datasets = {
            "census1881:even": bits[::2],
            "census1881:odd": bits[1::2],
        }

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            source_proc, target_proc, source_port, target_port = self.start_pair(tmp)
            with source_proc, target_proc:
                source = real_redis_client(source_port, "source")
                target = real_redis_client(target_port, "target")
                for key, key_bits in datasets.items():
                    self.seed_reroaring_int_array(source, key, key_bits, chunk_size=128)
                    self.assertEqual(source.execute(["R.BITCOUNT", key]), len(key_bits))
                self.seed_reroaring_int_array(source, "outside-census1881", bits[:128], chunk_size=128)

                rc, stdout, stderr = self.run_migrator(
                    self.migrator_scan_args(
                        source_port,
                        target_port,
                        manifest,
                        "--apply",
                        "--assume-frozen",
                        "--pattern", "census1881:*",
                        "--target-prefix", "native:",
                        "--page-size", "64",
                        "--pipeline-size", "64",
                    )
                )

                self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
                self.assertEqual(stderr, "")
                for key, key_bits in datasets.items():
                    self.assertIn(f"MIGRATED db=0 key={key} count={len(key_bits)}", stdout)
                    self.assert_native_dataset(target, "native:" + key, key_bits)
                self.assertEqual(target.execute(["EXISTS", "native:outside-census1881"]), 0)

            data = json.loads(manifest.read_text())
            entries = sorted(data["entries"], key=lambda entry: entry["key"])
            self.assertEqual([entry["key"] for entry in entries], sorted(datasets))
            for entry in entries:
                key_bits = datasets[entry["key"]]
                self.assertEqual(entry["state"], "committed")
                self.assertEqual(entry["source_type"], "reroaring")
                self.assertEqual(entry["destination_key"], "native:" + entry["key"])
                self.assertEqual(entry["cardinality"], len(key_bits))
                self.assertEqual(entry["validation"]["cardinality"], len(key_bits))
                self.assertEqual(len(entry["full_diff_offsets"]), len(key_bits))
            self.assertIn("census1881", source_name)

    def test_real_croaring_census1881_roaring64_migration_preserves_dataset(self):
        bits, source_name = load_census1881_realdata_bits(max_values=512, min_values=128)
        self.assertGreater(len(bits), 100)
        self.assertLessEqual(max(bits), 0xFFFFFFFF)

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            source_proc, target_proc, source_port, target_port = self.start_pair(tmp)
            with source_proc, target_proc:
                source = real_redis_client(source_port, "source")
                target = real_redis_client(target_port, "target")
                self.seed_roaring64_int_array(source, "census1881-64", bits, chunk_size=128)
                self.assertEqual(source.execute(["R64.BITCOUNT", "census1881-64"]), len(bits))

                rc, stdout, stderr = self.run_migrator(
                    self.migrator_args(
                        source_port,
                        target_port,
                        manifest,
                        "census1881-64",
                        "--page-size", "128",
                        "--pipeline-size", "128",
                    )
                )

                self.assertEqual(rc, 0, f"migrator failed:\n{stderr}")
                self.assertIn(f"MIGRATED db=0 key=census1881-64 count={len(bits)}", stdout)
                self.assertEqual(stderr, "")
                self.assert_native_dataset(target, "census1881-64", bits)

            data = json.loads(manifest.read_text())
            entry = data["entries"][0]
            self.assertEqual(entry["state"], "committed")
            self.assertEqual(entry["source_type"], "roaring64")
            self.assertEqual(entry["cardinality"], len(bits))
            self.assertEqual(entry["validation"]["cardinality"], len(bits))
            self.assertIn("census1881", source_name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
