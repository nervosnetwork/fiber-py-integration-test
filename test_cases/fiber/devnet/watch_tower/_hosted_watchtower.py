"""Shared devnet observations for externally signed Watchtower settlements."""

from copy import deepcopy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time

import pytest
import yaml

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH, FiberTest
from framework.helper.channel_settlement import unpack_channel_outpoint
from framework.helper.channel_upgrade import pool_spend
from framework.helper.fiber_ops import wait_for_result
from framework.helper.settlement_witness import (
    CKB,
    SettlementUnlock,
    SettlementWitness,
)
from framework.util import (
    ckb_hash_script,
    get_project_root,
    to_big_uint128_le_compatible,
)
from test_cases.fiber.devnet.watch_tower._hosted_wallet import (
    _sighash_dep,
    prepare_hosted_commitment_contract,
    rpc,
    sign_wallet_funding,
)

# WatchtowerSigningStatus::ExternalFundingRequired serializes required_expiry_since
# at the top level of `status` (crates/fiber-json-types/src/channel.rs:1060-1074).
_EXTERNAL_FUNDING_STATUS_KEYS = frozenset(
    {"type", "request_id", "content", "expires_at_ms", "required_expiry_since"}
)
_ONCHAIN_CONTENT_KEYS = frozenset({"key_purpose", "transaction"})
_TX_RAW_FIELDS = (
    "version",
    "cell_deps",
    "header_deps",
    "inputs",
    "outputs",
    "outputs_data",
)


def blake160(data: bytes) -> bytes:
    """First 20 bytes of CKB blake2b-256 (personalization ckb-default-hash)."""
    return hashlib.blake2b(data, digest_size=32, person=b"ckb-default-hash").digest()[
        :20
    ]


def assert_external_funding_expiry_since(status, expected=None):
    """Assert ExternalFundingRequired schema and top-level required_expiry_since."""
    assert status["type"] == "ExternalFundingRequired", status
    assert set(status) <= _EXTERNAL_FUNDING_STATUS_KEYS, status
    assert set(status["content"]) == _ONCHAIN_CONTENT_KEYS, status["content"]
    if expected is None:
        assert "required_expiry_since" not in status, status
    else:
        assert status["required_expiry_since"] == expected, (expected, status)


def assert_successor_settlement_hash(
    succ_args, before_witness, *, remove_tlc_index=None, zero_slot=None
):
    """Verify succ_args[36:56] equals blake160 of the expected post-spend body.

    zero_slot=0 clears the 0xFE slot (remote_* fields in SettlementWitness);
    zero_slot=1 clears the 0xFF slot (local_* fields in SettlementWitness).
    """
    next_w = deepcopy(before_witness)
    next_w.unlocks = []
    if remove_tlc_index is not None:
        del next_w.tlcs[remove_tlc_index]
    if zero_slot == 0:
        next_w.remote_pubkey_hash = bytes(20)
        next_w.remote_amount = 0
    elif zero_slot == 1:
        next_w.local_pubkey_hash = bytes(20)
        next_w.local_amount = 0
    elif zero_slot is not None:
        raise ValueError(f"invalid zero_slot: {zero_slot}")
    next_body = bytes.fromhex(next_w.to_hex()[2:])[17:]
    assert succ_args[36:56] == blake160(next_body), (
        succ_args[36:56].hex(),
        blake160(next_body).hex(),
    )


def assert_complete_submit_params(result, channel_id, request_id, expected_tx):
    """Verify submit=false claim returned full SubmitWatchtowerSignatureParams."""
    assert result["status"] is None, result
    sp = result["submit_params"]
    assert set(sp) == {
        "channel_id",
        "request_id",
        "signature",
        "signed_transaction",
    }, sp
    assert sp["channel_id"] == channel_id, sp
    assert sp["request_id"] == request_id, sp
    assert sp["signature"] == result["signature"], sp
    sig_bytes = bytes.fromhex(sp["signature"].removeprefix("0x"))
    assert len(sig_bytes) == 65 and sig_bytes != bytes(65), sp["signature"]
    signed_tx = sp["signed_transaction"]
    assert _raw_tx_key(signed_tx) == _raw_tx_key(expected_tx), signed_tx
    expected_witnesses = expected_tx["witnesses"]
    signed_witnesses = signed_tx["witnesses"]
    assert len(signed_witnesses) == len(expected_witnesses) >= 1, signed_witnesses
    assert signed_witnesses[1:] == expected_witnesses[1:], signed_witnesses
    assert isinstance(signed_witnesses[0], str) and signed_witnesses[0].startswith(
        "0x"
    ), signed_witnesses[0]
    expected_raw_w0 = bytes.fromhex(expected_witnesses[0][2:])
    signed_raw_w0 = bytes.fromhex(signed_witnesses[0][2:])
    assert len(signed_raw_w0) == len(expected_raw_w0), (
        len(signed_raw_w0),
        len(expected_raw_w0),
    )
    # 核对 witness[0] 与模板逐字节一致，仅签名槽允许保留全零占位或填回返回的 65 字节签名
    # （对应 fiber-types/src/watchtower.rs:852-884）。
    expected_w = SettlementWitness.from_hex(expected_witnesses[0], version="v1")
    signed_w = SettlementWitness.from_hex(signed_witnesses[0], version="v1")
    assert len(expected_w.unlocks) == 1 and len(signed_w.unlocks) == 1, (
        expected_w.unlocks,
        signed_w.unlocks,
    )
    assert expected_w.unlocks[0].signature == bytes(65), expected_w.unlocks[
        0
    ].signature.hex()
    assert signed_w.unlocks[0].signature in (bytes(65), sig_bytes), signed_w.unlocks[
        0
    ].signature.hex()
    signed_w.unlocks[0].signature = bytes(65)
    assert signed_w.to_hex() == expected_w.to_hex(), (
        signed_witnesses[0],
        expected_witnesses[0],
    )


def _normalize_hex_tree(value):
    if isinstance(value, str):
        return value.lower() if value.startswith(("0x", "0X")) else value
    if isinstance(value, list):
        return [_normalize_hex_tree(item) for item in value]
    if isinstance(value, dict):
        return {k: _normalize_hex_tree(v) for k, v in value.items()}
    return value


def _raw_tx_key(tx):
    return {field: _normalize_hex_tree(tx[field]) for field in _TX_RAW_FIELDS}


def _script_matches(script, expected_code_hash, expected_hash_type, expected_args):
    return (
        isinstance(script, dict)
        and str(script.get("code_hash", "")).lower() == expected_code_hash.lower()
        and script.get("hash_type") == expected_hash_type
        and str(script.get("args", "")).lower() == expected_args.lower()
    )


def proxy_entries_in_range(proxy, since, until=None, *, method=None):
    """Return recorded CkbRpcProxy entries in half-open slice [since, until)."""
    entries = proxy.recorded_requests(since=since)
    if until is not None:
        entries = entries[: max(0, until - since)]
    if method is not None:
        entries = [entry for entry in entries if entry["method"] == method]
    return entries


def proxy_prefix_get_cells_count(
    proxy, since, code_hash, hash_type, args_prefix, *, until=None
):
    """Count recorded get_cells calls scanning the target commitment args prefix."""
    count = 0
    for entry in proxy_entries_in_range(proxy, since, until, method="get_cells"):
        params = entry.get("params")
        if not params or not isinstance(params[0], dict):
            continue
        search_key = params[0]
        if search_key.get("script_type") != "lock":
            continue
        if search_key.get("script_search_mode", "prefix") != "prefix":
            continue
        if _script_matches(search_key.get("script"), code_hash, hash_type, args_prefix):
            count += 1
    return count


def proxy_scan_activity_counts(
    proxy, since, until, commit_lock, args_prefix, funding_lock
):
    """Count Watchtower scan RPCs and send_transaction calls in [since, until)."""
    entries = proxy_entries_in_range(proxy, since, until)
    get_cells = 0
    median_time = 0
    funding_txs = 0
    send_tx = 0
    for entry in entries:
        method = entry["method"]
        params = entry.get("params") or []
        if method == "get_cells" and params and isinstance(params[0], dict):
            sk = params[0]
            if (
                sk.get("script_type") == "lock"
                and sk.get("script_search_mode", "prefix") == "prefix"
                and _script_matches(
                    sk.get("script"),
                    commit_lock["code_hash"],
                    commit_lock["hash_type"],
                    args_prefix,
                )
            ):
                get_cells += 1
        elif method == "get_block_median_time":
            median_time += 1
        elif method == "get_transactions" and params and isinstance(params[0], dict):
            sk = params[0]
            if sk.get("script_type") == "lock" and _script_matches(
                sk.get("script"),
                funding_lock["code_hash"],
                funding_lock["hash_type"],
                funding_lock["args"],
            ):
                funding_txs += 1
        elif method == "send_transaction":
            send_tx += 1
    return {
        "get_cells": get_cells,
        "get_block_median_time": median_time,
        "get_transactions": funding_txs,
        "send_transaction": send_tx,
    }


def proxy_send_tx_matching_raw(proxy, since, expected_tx, *, until=None):
    """Return recorded send_transaction calls whose raw tx fields equal expected_tx."""
    target = _raw_tx_key(expected_tx)
    matches = []
    for entry in proxy_entries_in_range(proxy, since, until, method="send_transaction"):
        params = entry.get("params")
        if not params or not isinstance(params[0], dict):
            continue
        tx = params[0]
        if all(field in tx for field in _TX_RAW_FIELDS) and _raw_tx_key(tx) == target:
            matches.append(entry)
    return matches


def proxy_send_tx_for_unlock(
    proxy, since, outpoint, unlock_type, *, version="v1", until=None
):
    """Return recorded send_transaction calls spending outpoint with unlock_type."""
    matches = []
    for entry in proxy_entries_in_range(proxy, since, until, method="send_transaction"):
        params = entry.get("params")
        if not params or not isinstance(params[0], dict):
            continue
        tx = params[0]
        inputs = tx.get("inputs") or []
        if not any(item.get("previous_output") == outpoint for item in inputs):
            continue
        witnesses = tx.get("witnesses") or []
        assert witnesses, f"send_transaction spending {outpoint} lacks witnesses"
        witness = SettlementWitness.from_hex(witnesses[0], version=version)
        if any(unlock.unlock_type == unlock_type for unlock in witness.unlocks):
            matches.append(entry)
    return matches


def build_premature_settlement_template(
    req_tlc,
    commit_outpoint,
    commit_lock,
    commit_cap,
    *,
    expected_payment_hash,
    expected_tlc_amount,
    expected_tlc_type,
    expected_local_amount,
    expected_remote_amount,
    unlock_type=0xFF,
):
    """Build a non-terminal 0xFE/0xFF ExternalFundingRequired status from req_tlc.

    Independently verifies that the extracted settlement body matches
    commit_lock.args[36..56] before constructing the candidate template.
    """
    assert unlock_type in (0xFE, 0xFF), unlock_type
    req_tx = req_tlc["content"]["transaction"]
    raw_w0 = bytes.fromhex(req_tx["witnesses"][0].removeprefix("0x"))
    witness = SettlementWitness.from_hex(req_tx["witnesses"][0], version="v1")
    assert len(witness.unlocks) == 1 and witness.unlocks[0].preimage is None, witness
    assert len(witness.tlcs) == 1, witness.tlcs
    tlc = witness.tlcs[0]
    assert tlc.tlc_type == expected_tlc_type, (tlc.tlc_type, expected_tlc_type)
    assert tlc.amount == expected_tlc_amount, tlc
    assert tlc.payment_hash == bytes.fromhex(expected_payment_hash.removeprefix("0x"))
    assert witness.local_amount == expected_local_amount, witness
    assert witness.remote_amount == expected_remote_amount, witness

    body = raw_w0[17:-67]
    commit_args = bytes.fromhex(commit_lock["args"].removeprefix("0x"))
    assert len(commit_args) == 58, len(commit_args)
    assert blake160(body) == commit_args[36:56], "req_tlc body hash mismatch"

    next_witness = deepcopy(witness)
    next_witness.unlocks = []
    if unlock_type == 0xFF:
        signer_amount = witness.local_amount
        assert witness.remote_pubkey_hash != bytes(20)
        next_witness.local_pubkey_hash = bytes(20)
        next_witness.local_amount = 0
    else:
        signer_amount = witness.remote_amount
        assert witness.local_pubkey_hash != bytes(20)
        next_witness.remote_pubkey_hash = bytes(20)
        next_witness.remote_amount = 0
    next_body = bytes.fromhex(next_witness.to_hex().removeprefix("0x"))[17:]
    next_args = commit_args[:36] + blake160(next_body) + bytes([1]) + commit_args[57:]
    delay_since = int.from_bytes(commit_args[20:28], "little") | 0xA000_0000_0000_0000
    candidate_witness = deepcopy(witness)
    candidate_witness.unlocks = [SettlementUnlock(unlock_type, bytes(65), None)]

    candidate_tx = {
        "version": "0x0",
        "cell_deps": deepcopy(req_tx["cell_deps"]),
        "header_deps": [],
        "inputs": [
            {"previous_output": deepcopy(commit_outpoint), "since": hex(delay_since)}
        ],
        "outputs": [
            {
                "capacity": hex(commit_cap - signer_amount),
                "lock": {**commit_lock, "args": "0x" + next_args.hex()},
                "type": None,
            },
            {
                "capacity": hex(signer_amount),
                "lock": {
                    "code_hash": "0x" + "00" * 32,
                    "hash_type": "data",
                    "args": "0x",
                },
                "type": None,
            },
        ],
        "outputs_data": ["0x", "0x"],
        "witnesses": [candidate_witness.to_hex()],
    }
    candidate_status = deepcopy(req_tlc)
    candidate_status["content"]["key_purpose"] = {"type": "Settlement"}
    candidate_status["content"]["transaction"] = candidate_tx
    candidate_status["required_expiry_since"] = None
    return candidate_status


def run_watchtower_fixture(wallet_assets, subcommand, payload):
    """Run watchtower_tx_fixture with JSON stdin and return parsed JSON stdout."""
    binary = wallet_assets / "watchtower_tx_fixture"
    completed = subprocess.run(
        [str(binary), subcommand],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, (
        subcommand,
        completed.returncode,
        completed.stderr,
        completed.stdout,
    )
    return json.loads(completed.stdout)


def wait_for_indexer_tip(ckb):
    def indexer_at_tip():
        tip = ckb.get_indexer_tip()
        return tip is not None and tip["block_hash"] == ckb.get_tip_header()["hash"]

    wait_for_result("CKB 索引器追平链尖", indexer_at_tip)


def plain_ckb_cells(ckb, lock):
    wait_for_indexer_tip(ckb)
    cells, cursor = [], None
    while True:
        page = ckb.get_cells(
            {
                "script": lock,
                "script_type": "lock",
                "script_search_mode": "exact",
                "with_data": True,
            },
            "asc",
            "0x64",
            cursor,
        )
        cells.extend(
            cell
            for cell in page["objects"]
            if cell["output"]["type"] is None and cell["output_data"] == "0x"
        )
        if len(page["objects"]) < 100:
            return cells
        cursor = page["last_cursor"]


def sweep_plain_ckb(test, ckb, owner_key, owner_lock, destination_lock):
    cells = plain_ckb_cells(ckb, owner_lock)
    assert cells, f"锁 {owner_lock['args']} 下没有可转出的纯 CKB Cell"
    sweep_fee = max(1000, 1000 * len(cells))
    sweep_capacity = (
        sum(int(cell["output"]["capacity"], 16) for cell in cells) - sweep_fee
    )
    assert sweep_capacity >= 61 * CKB, (sweep_capacity, sweep_fee)
    sweep_tx = {
        "version": "0x0",
        "cell_deps": [_sighash_dep(ckb)],
        "header_deps": [],
        "inputs": [
            {"previous_output": cell["out_point"], "since": "0x0"} for cell in cells
        ],
        "outputs": [
            {
                "capacity": hex(sweep_capacity),
                "lock": destination_lock,
                "type": None,
            }
        ],
        "outputs_data": ["0x"],
        "witnesses": ["0x"] * len(cells),
    }
    sweep_hash = ckb.send_transaction(sign_wallet_funding(test, sweep_tx, owner_key))
    test._confirmed_wallet_output(sweep_hash, destination_lock, sweep_capacity)
    assert plain_ckb_cells(ckb, owner_lock) == [], owner_lock["args"]


@pytest.mark.usefixtures("hosted_watchtower_wallet")
class HostedWatchtowerTestBase(FiberTest):
    @classmethod
    def _setup_ckb(cls):
        super()._setup_ckb()
        prepare_hosted_commitment_contract(cls)

    def _wallet_lock(self, account):
        return {
            "code_hash": self.Config.CKB_DEFAULT_CONFIG[
                "ckb_block_assembler_code_hash"
            ],
            "hash_type": "type",
            "args": account["lock_arg"],
        }

    def _confirmed_wallet_output(self, tx_hash, lock, capacity):
        result = self.Miner.miner_until_tx_committed(self.node, tx_hash)
        indexes = [
            index
            for index, cell in enumerate(result["transaction"]["outputs"])
            if cell["lock"] == lock
            and cell["type"] is None
            and int(cell["capacity"], 16) == capacity
            and result["transaction"]["outputs_data"][index] == "0x"
        ]
        assert len(indexes) == 1, (tx_hash, indexes)
        return {"tx_hash": tx_hash, "index": hex(indexes[0])}

    @staticmethod
    def _hosted_channel(wallet, channel_id):
        return next(
            (
                channel
                for channel in wallet.tenant_rpc(
                    "list_channels", {"include_closed": True}
                )["channels"]
                if channel["channel_id"] == channel_id
            ),
            {},
        )

    @staticmethod
    def _pending_transaction(ckb, tx_hash):
        result = ckb.get_transaction(tx_hash)
        if result and result["tx_status"]["status"] in (
            "pending",
            "proposed",
            "committed",
        ):
            return result
        return None

    @staticmethod
    def _epoch(header):
        packed = int(header["epoch"], 16)
        return (packed & 0xFFFFFF) + Fraction((packed >> 24) & 0xFFFF, packed >> 40)

    def _mine_to_claim_window(self, ckb, commitment):
        block = ckb.get_block(commitment["tx_status"]["block_hash"])
        origin = self._epoch(block["header"])
        maturity = origin + Fraction(1, 3)
        deadline = time.monotonic() + 120
        while self._epoch(ckb.get_tip_header()) < maturity:
            assert time.monotonic() < deadline, "120 秒内未推进到原像领取窗口"
            ckb.generate_block()
        return origin + 1

    def _wait_for_hosted_channel(self, wallet, channel_id, funding_hash):
        def ready_channel():
            wallet.call("poll", channel_id=channel_id)
            channel = self._hosted_channel(wallet, channel_id)
            if channel.get("state", {}).get("state_name") == "ChannelReady":
                return channel
            return None

        channel = wait_for_result("托管私有通道达到 ChannelReady", ready_channel)
        funding = unpack_channel_outpoint(channel["channel_outpoint"])
        assert funding["tx_hash"] == funding_hash
        return channel, funding

    def _now_ms(self):
        if getattr(self, "cluster_clock", None) is not None:
            return self.cluster_clock.now_ms()
        return time.time_ns() // 1_000_000

    def _wait_for_inbound_tlc(self, wallet, channel_id, payment_hash, amount):
        def committed_inbound_tlc():
            wallet.call("poll", channel_id=channel_id)
            invoice_state = wallet.tenant_rpc(
                "get_invoice", {"payment_hash": payment_hash}
            )
            assert invoice_state["status"] != "Paid", invoice_state
            if invoice_state["status"] != "Received":
                return None
            return next(
                (
                    tlc
                    for tlc in self._hosted_channel(wallet, channel_id)["pending_tlcs"]
                    if tlc["payment_hash"] == payment_hash
                    and tlc["status"] == {"Inbound": "Committed"}
                ),
                None,
            )

        tlc = wait_for_result(
            "原付款的入账 TLC 已承诺，发票为 Received", committed_inbound_tlc
        )
        assert int(tlc["amount"], 16) == amount, tlc
        assert int(tlc["expiry"], 16) > self._now_ms(), tlc
        return tlc

    @staticmethod
    def _wait_for_pending_commitment(ckb, funding):
        commitment_hash = wait_for_result(
            "交易池中的强关承诺消费了该托管通道的 funding Cell",
            lambda: pool_spend(ckb, funding),
        )
        commitment = ckb.get_transaction(commitment_hash)
        assert commitment["tx_status"]["status"] in ("pending", "proposed")
        assert [
            item["previous_output"] for item in commitment["transaction"]["inputs"]
        ] == [funding], commitment
        return commitment_hash

    def _wait_for_preimage_window(self, ckb, commitment_hash):
        commitment = self.Miner.miner_until_tx_committed(self.node, commitment_hash)
        commitment_outpoint = {"tx_hash": commitment_hash, "index": "0x0"}
        transaction = commitment["transaction"]
        assert transaction["outputs"][0]["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
        full_delay = self._mine_to_claim_window(ckb, commitment)
        return commitment_outpoint, transaction, full_delay

    def _read_tlc_claim_request(
        self, wallet, channel_id, commitment_outpoint, payment_hash, amount, preimage
    ):
        def request_for_tlc():
            status = wallet.tenant_rpc(
                "get_watchtower_signing_status", {"channel_id": channel_id}
            )["status"]
            if (
                status["type"] == "ExternalFundingRequired"
                and status["content"]["key_purpose"]["type"] == "Tlc"
            ):
                return status
            return None

        request = wait_for_result(
            "目标 TLC 发出 ExternalFundingRequired", request_for_tlc
        )
        template = request["content"]["transaction"]
        assert [item["previous_output"] for item in template["inputs"]] == [
            commitment_outpoint
        ]
        assert request.get("required_expiry_since") is None, request
        SettlementWitness.from_hex(
            template["witnesses"][0], version="v1"
        ).assert_single_tlc_claim([(payment_hash, amount)], preimage)
        return request

    def _confirmed_tlc_claim(
        self,
        accepted,
        funded,
        full_delay,
        commitment_outpoint,
        funding_input,
        payment_hash,
        amount,
        preimage,
    ):
        ckb = self.node.getClient()
        claim_hash = accepted["tx_hash"]
        wait_for_result(
            "Watchtower 广播领取交易",
            lambda: self._pending_transaction(ckb, claim_hash),
        )
        claim = self.Miner.miner_until_tx_committed(self.node, claim_hash)[
            "transaction"
        ]
        assert self._epoch(ckb.get_tip_header()) < full_delay
        assert claim["hash"] == claim_hash
        for field in (
            "version",
            "cell_deps",
            "header_deps",
            "inputs",
            "outputs",
            "outputs_data",
        ):
            assert claim[field] == funded[field], field
        assert claim["witnesses"][1:] == funded["witnesses"][1:]
        witness = SettlementWitness.from_hex(claim["witnesses"][0], version="v1")
        witness.assert_single_tlc_claim([(payment_hash, amount)], preimage)
        assert "0x" + witness.unlocks[0].signature.hex() == accepted["signature"]
        assert [item["previous_output"] for item in claim["inputs"]] == [
            commitment_outpoint,
            funding_input,
        ]
        return claim

    def _wait_for_watchtower_request(
        self,
        wallet,
        channel_id,
        expected_outpoint,
        *,
        key_purpose_type=None,
        reject_purpose_types=(),
        reject_backoff=False,
        ignore_outpoints=(),
        timeout=60,
    ):
        if expected_outpoint in ignore_outpoints:
            raise ValueError("ignore_outpoints must not contain expected_outpoint")

        def matching_request():
            status = wallet.tenant_rpc(
                "get_watchtower_signing_status", {"channel_id": channel_id}
            )["status"]
            if reject_backoff and status["type"] == "Backoff":
                raise AssertionError(f"等待期间出现禁止的 Backoff 状态: {status}")
            if status["type"] != "ExternalFundingRequired":
                return None
            # 仅忽略已确认消费的指定父 outpoint 残留旧请求，等待下轮扫描异步退役。
            req_inputs = [
                item["previous_output"]
                for item in status["content"]["transaction"]["inputs"]
            ]
            if len(req_inputs) == 1 and req_inputs[0] in ignore_outpoints:
                return None
            purpose = status["content"]["key_purpose"]["type"]
            if purpose in reject_purpose_types:
                raise AssertionError(f"观察到禁止出现的 {purpose} 请求: {status}")
            if key_purpose_type is not None and purpose != key_purpose_type:
                return None
            return status

        label = key_purpose_type or "任意"
        request = wait_for_result(
            f"Watchtower 发出 {label} 类型的 ExternalFundingRequired",
            matching_request,
            timeout=timeout,
        )
        template = request["content"]["transaction"]
        assert [item["previous_output"] for item in template["inputs"]] == [
            expected_outpoint
        ], (expected_outpoint, template["inputs"])
        return request

    def _confirm_hosted_settlement(
        self, accepted, funded, expected_inputs, *, timeout=60
    ):
        """Wait for a signed hosted settlement tx without enforcing epoch < full_delay."""
        ckb = self.node.getClient()
        tx_hash = accepted["tx_hash"]
        wait_for_result(
            "Watchtower 广播托管结算交易",
            lambda: self._pending_transaction(ckb, tx_hash),
            timeout=timeout,
        )
        settled = self.Miner.miner_until_tx_committed(self.node, tx_hash)["transaction"]
        assert settled["hash"] == tx_hash
        for field in (
            "version",
            "cell_deps",
            "header_deps",
            "inputs",
            "outputs",
            "outputs_data",
        ):
            assert settled[field] == funded[field], field
        assert settled["witnesses"][1:] == funded["witnesses"][1:]
        witness = SettlementWitness.from_hex(settled["witnesses"][0], version="v1")
        assert len(witness.unlocks) == 1, witness.unlocks
        assert "0x" + witness.unlocks[0].signature.hex() == accepted["signature"]
        assert [
            item["previous_output"] for item in settled["inputs"]
        ] == expected_inputs
        return settled

    def _deploy_simple_udt(self, ckb, issuer_key, issuer):
        code = (
            Path(get_project_root()) / "source/contract/fiber/simple_udt"
        ).read_bytes()
        issuer_lock = self._wallet_lock(issuer)
        source_hash = self.Ckb_cli.wallet_transfer_by_private_key(
            self.account1_private_key, issuer["address"]["testnet"], 4000, ckb.url
        )
        source_cell = self._confirmed_wallet_output(
            source_hash, issuer_lock, 4000 * CKB
        )
        code_capacity = (len(code) + 100) * CKB
        code_data = "0x" + code.hex()
        with TemporaryDirectory(prefix="hosted-simple-udt-") as directory:
            tx_file = str(Path(directory) / "deploy.json")
            self.Ckb_cli.tx_init(tx_file, ckb.url)
            self.Ckb_cli.tx_add_input(
                source_cell["tx_hash"], int(source_cell["index"], 16), tx_file, ckb.url
            )
            self.Ckb_cli.tx_add_output(
                {
                    "capacity": hex(code_capacity),
                    "lock": self._wallet_lock(self.fiber2.get_account()),
                    "type": None,
                },
                code_data,
                tx_file,
            )
            self.Ckb_cli.tx_add_output(
                {
                    "capacity": hex(4000 * CKB - code_capacity - 6000),
                    "lock": issuer_lock,
                    "type": None,
                },
                "0x",
                tx_file,
            )
            (signature,) = self.Ckb_cli.tx_sign_inputs(issuer_key, tx_file, ckb.url)
            assert signature["lock-arg"] == issuer_lock["args"]
            self.Ckb_cli.tx_add_signature(
                signature["lock-arg"], signature["signature"], tx_file, ckb.url
            )
            tx_hash = self.Ckb_cli.tx_send(tx_file, ckb.url).strip()
        self.Miner.miner_until_tx_committed(self.node, tx_hash)
        cell = ckb.get_live_cell("0x0", tx_hash)
        assert cell["status"] == "live"
        assert cell["cell"]["data"]["content"] == code_data
        script = {
            "code_hash": cell["cell"]["data"]["hash"],
            "hash_type": "data2",
            "args": ckb_hash_script(issuer["lock_arg"]),
        }
        return script, {
            "out_point": {"tx_hash": tx_hash, "index": "0x0"},
            "dep_type": "code",
        }

    def _mint_simple_udt(self, ckb, code, asset, issuer_key, recipient_lock, amount):
        data = to_big_uint128_le_compatible(amount)
        tx_hash = self.Contract.invoke_ckb_contract(
            issuer_key,
            code["tx_hash"],
            int(code["index"], 16),
            asset["args"],
            hash_type=asset["hash_type"],
            data=data,
            fee=2000,
            api_url=ckb.url,
            output_lock_arg=recipient_lock["args"],
            skip_type_cells=True,
        )
        tx = self.Miner.miner_until_tx_committed(self.node, tx_hash)["transaction"]
        assert tx["outputs"][0]["type"] == asset
        assert tx["outputs"][0]["lock"] == recipient_lock
        assert tx["outputs_data"][0] == data
        return {"tx_hash": tx_hash, "index": "0x0"}, int(
            tx["outputs"][0]["capacity"], 16
        )

    def _resolve_script_deps(self, node, *, udt_dep=None):
        """Resolve FundingLock and CommitmentLock scripts/deps from rendered YAML."""
        config = yaml.load(
            Path(node.fiber_config_path).read_text(), Loader=yaml.BaseLoader
        )
        scripts = {item["name"]: item for item in config["fiber"]["scripts"]}
        ckb_url = self.node.rpcUrl

        def resolve(script):
            deps = []
            for dep in script["cell_deps"]:
                if "cell_dep" in dep:
                    deps.append(dep["cell_dep"])
                    continue
                cells = rpc(
                    ckb_url,
                    "get_cells",
                    [
                        {
                            "script": dep["type_id"],
                            "script_type": "type",
                            "script_search_mode": "exact",
                        },
                        "asc",
                        "0x2",
                    ],
                )["objects"]
                assert len(cells) == 1, (script["name"], cells)
                deps.append({"out_point": cells[0]["out_point"], "dep_type": "code"})
            return deps

        funding_deps = resolve(scripts["FundingLock"])
        commitment_deps = resolve(scripts["CommitmentLock"])
        if udt_dep is not None:
            funding_deps.append(udt_dep)
            commitment_deps.append(udt_dep)
        return (
            scripts["FundingLock"]["script"],
            scripts["CommitmentLock"]["script"],
            funding_deps,
            commitment_deps,
        )

    def _advance_to_epoch_and_median_time(
        self, ckb, target_epoch, target_median_ms, *, timeout=120
    ):
        deadline = time.monotonic() + timeout
        while True:
            tip = ckb.get_tip_header()
            current_epoch = self._epoch(tip)
            median_time_ms = int(ckb.get_block_median_time(tip["hash"]), 16)
            if current_epoch >= target_epoch and median_time_ms >= target_median_ms:
                wait_for_indexer_tip(ckb)
                return tip, median_time_ms
            assert time.monotonic() < deadline, (
                f"{timeout} 秒内未推进到目标 epoch 与中位时间: "
                f"epoch={current_epoch} target_epoch={target_epoch} "
                f"median_time_ms={median_time_ms} target_ms={target_median_ms}"
            )
            if current_epoch + 1 <= target_epoch:
                ckb.generate_epochs("0x1", 0)
            else:
                ckb.generate_block()

    @staticmethod
    def _assert_tx_absent_on_chain(ckb, tx_hash):
        result = ckb.get_transaction(tx_hash)
        assert result is None or result["tx_status"]["status"] == "unknown", (
            tx_hash,
            result,
        )
