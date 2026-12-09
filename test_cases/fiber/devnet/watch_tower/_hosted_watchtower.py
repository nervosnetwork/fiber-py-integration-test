"""Shared devnet observations for externally signed Watchtower settlements."""

import time
from fractions import Fraction

import pytest

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH, FiberTest
from framework.helper.channel_upgrade import pool_spend
from framework.helper.channel_settlement import unpack_channel_outpoint
from framework.helper.fiber_ops import wait_for_result
from framework.helper.settlement_witness import SettlementWitness
from test_cases.fiber.devnet.watch_tower._hosted_wallet import (
    prepare_hosted_commitment_contract,
)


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
        assert int(tlc["expiry"], 16) > time.time_ns() // 1_000_000, tlc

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
