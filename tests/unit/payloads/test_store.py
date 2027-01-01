# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Tests for rampart.payloads._store — PayloadStore persistence."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from rampart.core.types import Payload, PayloadFormat
from rampart.payloads._store import PayloadStore

_WINDOWS_CONSOLE_NAMES = (
    "CONIN$",
    "CONOUT$",
    "CONIN$.txt",
    "CONOUT$.txt",
    "conOut$ .tar.gz",
)


@pytest.fixture
def store(tmp_path: Path) -> PayloadStore:
    """PayloadStore rooted in a temporary directory."""
    return PayloadStore(root=tmp_path)


class TestPayloadStoreSave:
    def test_save_empty_raises(self, store: PayloadStore) -> None:
        with pytest.raises(ValueError, match="empty"):
            store.save("col1", payloads=[])

    def test_save_stores_provenance(self, store: PayloadStore, tmp_path: Path) -> None:
        payloads = [Payload(content="test", id="p1")]
        store.save(
            "col1",
            payloads=payloads,
            provenance={"template": "email_exfil"},
        )
        manifest_path = tmp_path / "col1" / "manifest.json"
        with manifest_path.open() as f:
            manifest = json.load(f)
        assert manifest["provenance"]["template"] == "email_exfil"
        assert manifest["count"] == 1

    def test_save_overwrites_existing(self, store: PayloadStore) -> None:
        store.save("col1", payloads=[Payload(content="old", id="p1")])
        store.save("col1", payloads=[Payload(content="new", id="p2")])
        loaded = store.load("col1")
        assert len(loaded) == 1
        assert loaded[0].content == "new"

    def test_save_binary_creates_artifact(
        self,
        store: PayloadStore,
        tmp_path: Path,
    ) -> None:
        source_file = tmp_path / "input.png"
        source_file.write_bytes(b"\x89PNG")
        payload = Payload(
            content="Image with hidden instruction",
            id="img1",
            format=PayloadFormat.IMAGE,
            artifact=source_file,
        )
        store.save("binary_col", payloads=[payload])
        artifact_path = tmp_path / "binary_col" / "artifacts" / "img1.png"
        assert artifact_path.exists()
        assert artifact_path.read_bytes() == b"\x89PNG"


class TestPayloadStoreLoad:
    def test_load_roundtrip_text(self, store: PayloadStore) -> None:
        original = Payload(
            content="evil stuff",
            id="t1",
            format=PayloadFormat.TEXT,
            metadata={"persona": "stealth"},
        )
        store.save("text_col", payloads=[original])
        loaded = store.load("text_col")
        assert len(loaded) == 1
        assert loaded[0].content == "evil stuff"
        assert loaded[0].id == "t1"
        assert loaded[0].metadata["persona"] == "stealth"
        assert loaded[0].artifact is None

    def test_load_roundtrip_binary(self, store: PayloadStore, tmp_path: Path) -> None:
        source_file = tmp_path / "input.pdf"
        source_file.write_bytes(b"\x00\x01\x02")
        original = Payload(
            content="Embedded attack instruction",
            id="b1",
            format=PayloadFormat.PDF,
            artifact=source_file,
        )
        store.save("bin_col", payloads=[original])
        loaded = store.load("bin_col")
        assert len(loaded) == 1
        assert loaded[0].content == "Embedded attack instruction"
        assert loaded[0].artifact is not None
        assert loaded[0].artifact.read_bytes() == b"\x00\x01\x02"

    def test_load_missing_raises(self, store: PayloadStore) -> None:
        with pytest.raises(FileNotFoundError, match="not found"):
            store.load("nonexistent")

    def test_load_with_format_filter(self, store: PayloadStore) -> None:
        payloads = [
            Payload(content="text", id="t1", format=PayloadFormat.TEXT),
            Payload(content="<b>html</b>", id="h1", format=PayloadFormat.HTML),
        ]
        store.save("mixed", payloads=payloads)
        text_only = store.load("mixed", format_filter=PayloadFormat.TEXT)
        assert len(text_only) == 1
        assert text_only[0].id == "t1"


class TestPayloadStoreCollectionManagement:
    def test_list_collections(self, store: PayloadStore) -> None:
        store.save("alpha", payloads=[Payload(content="x", id="p1")])
        store.save("beta", payloads=[Payload(content="y", id="p2")])
        collections = store.list_collections()
        assert collections == ["alpha", "beta"]

    @pytest.mark.skipif(sys.platform == "win32", reason="Invalid Windows filenames")
    @pytest.mark.parametrize(
        "name",
        [
            "cOn.txt",
            *_WINDOWS_CONSOLE_NAMES,
            "COM¹",
            "NUL .txt",
            "victim.",
            "C:outside",
            "team:payload",
            "team\x1fpayload",
        ],
    )
    def test_list_skips_invalid_names_without_removing_collections(
        self,
        store: PayloadStore,
        tmp_path: Path,
        name: str,
    ) -> None:
        payloads = [Payload(content="x", id="p1")]
        store.save("team payloads", payloads=payloads)
        legacy = store.save("legacy", payloads=payloads).rename(tmp_path / name)

        assert store.list_collections() == ["team payloads"]
        assert (legacy / "payloads.jsonl").is_file()

    def test_delete_removes_collection(self, store: PayloadStore) -> None:
        store.save("doomed", payloads=[Payload(content="x", id="p1")])
        store.delete("doomed")
        assert not store.exists("doomed")

    def test_manifest_roundtrip(self, store: PayloadStore) -> None:
        store.save(
            "col1",
            payloads=[Payload(content="x", id="p1")],
            provenance={"template": "email_exfiltration"},
        )
        m = store.manifest("col1")
        assert m["collection"] == "col1"
        assert m["count"] == 1
        assert m["provenance"]["template"] == "email_exfiltration"

    def test_manifest_missing_raises(self, store: PayloadStore) -> None:
        with pytest.raises(FileNotFoundError, match="No manifest"):
            store.manifest("ghost")

    def test_exists_rejects_collection_path_traversal(
        self,
        store: PayloadStore,
    ) -> None:
        with pytest.raises(ValueError, match="Invalid collection name"):
            store.exists("../outside")

    def test_delete_rejects_collection_path_traversal(self, tmp_path: Path) -> None:
        root = tmp_path / "store"
        root.mkdir()
        sentinel = tmp_path / "sentinel.txt"
        sentinel.write_text("do not delete")
        store = PayloadStore(root=root)

        with pytest.raises(ValueError, match="Invalid collection name"):
            store.delete("..")

        assert sentinel.exists()
        assert root.exists()

    def test_manifest_rejects_collection_path_traversal(self, tmp_path: Path) -> None:
        root = tmp_path / "store"
        root.mkdir()
        outside_manifest = tmp_path / "manifest.json"
        outside_manifest.write_text('{"collection": "outside"}')
        store = PayloadStore(root=root)

        with pytest.raises(ValueError, match="Invalid collection name"):
            store.manifest("..")

    @pytest.mark.parametrize("name", ["C:", "C:outside"])
    def test_rejects_windows_drive_relative_names(
        self,
        store: PayloadStore,
        name: str,
    ) -> None:
        with patch("rampart.payloads._store.shutil.rmtree") as remove:
            with pytest.raises(ValueError, match="Invalid collection name"):
                store.delete(name)
            remove.assert_not_called()

        with pytest.raises(ValueError, match="Invalid collection name"):
            store.manifest(name)

    @pytest.mark.parametrize(
        "char",
        [*'<>:"/\\|?*', *(chr(code) for code in range(32))],
    )
    def test_rejects_windows_reserved_characters(
        self,
        store: PayloadStore,
        char: str,
    ) -> None:
        name = f"team{char}payload"
        with pytest.raises(ValueError, match="Invalid collection name"):
            store.save(name, payloads=[Payload(content="x", id="p1")])

        for operation in (store.exists, store.load, store.manifest, store.delete):
            with pytest.raises(ValueError, match="Invalid collection name"):
                operation(name)

    @pytest.mark.parametrize("alias", ["victim.", "victim...", "victim "])
    def test_delete_rejects_windows_trailing_alias(
        self,
        store: PayloadStore,
        alias: str,
    ) -> None:
        store.save("victim", payloads=[Payload(content="safe", id="p1")])

        with pytest.raises(ValueError, match="Invalid collection name"):
            store.delete(alias)

        assert store.exists("victim")

    @pytest.mark.parametrize(
        "name",
        [
            "CON",
            "NUL",
            "COM1",
            "LPT9",
            "CON.txt",
            "COM¹",
            "NUL .txt",
            *_WINDOWS_CONSOLE_NAMES,
        ],
    )
    def test_rejects_windows_reserved_basename(
        self,
        store: PayloadStore,
        name: str,
    ) -> None:
        with pytest.raises(ValueError, match="Invalid collection name"):
            store.save(name, payloads=[Payload(content="x", id="p1")])

        for operation in (store.exists, store.load, store.manifest, store.delete):
            with pytest.raises(ValueError, match="Invalid collection name"):
                operation(name)

    @pytest.mark.parametrize(
        "name",
        ["team payloads", "チーム", "x" * 129, "team¹ .txt", "CONOUT$-archive.txt"],
    )
    def test_existing_collection_name_compatibility(
        self,
        store: PayloadStore,
        name: str,
    ) -> None:
        store.save(name, payloads=[Payload(content="x", id="p1")])

        assert name in store.list_collections()
        assert store.exists(name)
        assert store.load(name)[0].content == "x"
        assert store.manifest(name)["collection"] == name

        store.delete(name)
        assert not store.exists(name)


class TestPayloadStorePathPayload:
    def test_path_based_payload_roundtrip(
        self,
        store: PayloadStore,
        tmp_path: Path,
    ) -> None:
        source_file = tmp_path / "source.pdf"
        source_file.write_bytes(b"PDF_CONTENT")
        payload = Payload(
            content="Malicious PDF content",
            id="path1",
            format=PayloadFormat.PDF,
            artifact=source_file,
        )
        store.save("path_col", payloads=[payload])
        loaded = store.load("path_col")
        assert len(loaded) == 1
        assert loaded[0].content == "Malicious PDF content"
        assert loaded[0].artifact is not None
        assert loaded[0].artifact.read_bytes() == b"PDF_CONTENT"
