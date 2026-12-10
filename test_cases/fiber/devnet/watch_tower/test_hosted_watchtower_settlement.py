"""PR #1783 的托管通道链上领取回归。"""

import time

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH
from framework.helper.channel_settlement import ChannelSettlement
from framework.helper.fiber_ops import calculate_payment_hash, wait_for_result
from framework.helper.settlement_witness import CKB
from test_cases.fiber.devnet.watch_tower._hosted_wallet import (
    HostedWallet,
    fund_ckb_claim,
    rpc,
    sign_wallet_funding,
    start_hosted_public_node,
)
from test_cases.fiber.devnet.watch_tower._hosted_watchtower import (
    HostedWatchtowerTestBase,
)


class TestHostedWatchtowerSettlement(HostedWatchtowerTestBase):
    tmp_path_name = "tmp/hosted-watchtower-settlement"
    ckb_rpc_port = 27601
    ckb_p2p_port = 27602
    fiber1_rpc_port = 27603
    fiber1_p2p_port = 27604
    fiber2_rpc_port = 27605
    fiber2_p2p_port = 27606
    extra_fiber_rpc_port = 27620
    extra_fiber_p2p_port = 27630

    # TEST-MAP: LSP-WATCHTOWER-05
    def test_hosted_wallet_funds_small_ckb_tlc_claim(self):
        """
        1. 建立付款节点到 Public T 的普通 CKB 通道，以及租户到 Public T 的托管私有通道，为双方各保留一枚独立的手续费 Cell。
        2. 向租户的 1 CKB 持单发票付款，核对原付款哈希对应的入账 TLC 已承诺且尚未到期。
        3. Public T 强关，租户授权并向 Watchtower 注册原像；确认承诺交易并推进到可领取窗口。
        4. 读取目标 TLC 的待签模板，使用租户的 100 CKB Cell 补足输出和矿工费，由 SDK 验链、签名并提交。
        5. 等领取交易上链，核对原像、附加输入、租户净到账和运营方备用 Cell。
        """
        # 付款节点走普通私有 CKB 通道到 Public T，再走托管私有 CKB 通道到 Alice。
        # 1. 建立付款通道和托管私有通道，独立保留两枚手续费 Cell。
        ckb = self.node.getClient()
        payer = self.fiber1
        public_t, operator_token = start_hosted_public_node(
            self, self.generate_account(2500)
        )
        public_pubkey = public_t.get_pubkey()
        payer.connect_peer(public_t)
        wait_for_result(
            "付款节点收到 Public T 的节点公告",
            lambda: any(
                node["pubkey"] == public_pubkey
                for node in payer.get_client().graph_nodes()["nodes"]
            ),
        )
        payer.get_client().open_channel(
            {"pubkey": public_pubkey, "funding_amount": hex(500 * CKB), "public": False}
        )
        self.wait_for_channel_state(payer.get_client(), public_pubkey, "ChannelReady")
        alice_key = self.generate_account(900)
        alice = self.Ckb_cli.util_key_info_by_private_key(alice_key)
        alice_lock = self._wallet_lock(alice)
        operator = public_t.get_account()
        operator_lock = self._wallet_lock(operator)
        assert alice_lock != operator_lock
        with HostedWallet(
            public_t, ckb.url, operator_token, self.hosted_wallet_assets
        ) as wallet:
            wallet.configure_chain(self)
            status = wallet.status
            opened = wallet.call(
                "open",
                timeout=120,
                params={
                    "pubkey": public_pubkey,
                    "public": False,
                    "funding_amount": hex(500 * CKB),
                    "commitment_fee_rate": hex(1000),
                    "commitment_delay_epoch": "0x10000000001",
                    "tlc_expiry_delta": hex(4 * 60 * 60 * 1000),
                    "shutdown_script": alice_lock,
                    "funding_lock_script": alice_lock,
                    "external_channel_signer": status["channel_open_signer_material"],
                },
            )
            channel_id = opened["channel_id"]
            signed_funding = sign_wallet_funding(
                self, opened["unsigned_funding_tx"], alice_key
            )
            funding_hash = wallet.tenant_rpc(
                "submit_signed_funding_tx",
                {"channel_id": channel_id, "signed_funding_tx": signed_funding},
            )["funding_tx_hash"]
            channel, funding = self._wait_for_hosted_channel(
                wallet, channel_id, funding_hash
            )
            assert int(channel["remote_balance"], 16) >= CKB, channel
            reserve = 100 * CKB
            reserve_hash = self.Ckb_cli.wallet_transfer_by_private_key(
                self.account1_private_key, alice["address"]["testnet"], 100, ckb.url
            )
            alice_reserve = self._confirmed_wallet_output(
                reserve_hash, alice_lock, reserve
            )
            operator_hash = self.Ckb_cli.wallet_transfer_by_private_key(
                self.account1_private_key, operator["address"]["testnet"], 100, ckb.url
            )
            operator_reserve = self._confirmed_wallet_output(
                operator_hash, operator_lock, reserve
            )

            # 2. 付款并确认目标 1 CKB TLC 已承诺而且仍可通过原像领取。
            amount = CKB
            preimage = "0x" + "22" * 32
            day_ms = 24 * 60 * 60 * 1000
            payment_hash = calculate_payment_hash(preimage, "ckb_hash")
            now_ms = time.time_ns() // 1_000_000
            wallet.call(
                "authorize_invoice",
                channel_id=channel_id,
                preimage=preimage,
                terms={
                    "payment_hash": payment_hash,
                    "hash_algorithm": "ckb_hash",
                    "inbound": True,
                    "amount": amount,
                    "expires_at_ms": now_ms + 3_600_000,
                    "min_tlc_expiry_delta_ms": day_ms,
                    "max_tlc_expiry_ms": now_ms + 7 * day_ms + 3_600_000,
                },
            )
            invoice = wallet.tenant_rpc(
                "new_invoice",
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "expiry": hex(3600),
                    "final_expiry_delta": hex(day_ms),
                    "allow_trampoline_routing": True,
                    "payment_hash": payment_hash,
                },
            )
            payment = payer.get_client().send_payment(
                {
                    "invoice": invoice["invoice_address"],
                    "max_fee_amount": hex(CKB),
                    "tlc_expiry_limit": hex(7 * day_ms),
                }
            )
            assert payment["payment_hash"] == payment_hash, payment
            self._wait_for_inbound_tlc(wallet, channel_id, payment_hash, amount)

            # 3. Public T 强关；在承诺确认前让租户仅向 Watchtower 注册原像。
            self.node.stop_miner()
            rpc(
                public_t.get_client().url,
                "shutdown_channel",
                [{"channel_id": channel_id, "force": True}],
                token=operator_token,
            )
            commitment_hash = self._wait_for_pending_commitment(ckb, funding)
            wallet.call(
                "release_preimage",
                channel_id=channel_id,
                payment_hash=payment_hash,
                preimage=preimage,
            )
            commitment_outpoint, _, full_delay = self._wait_for_preimage_window(
                ckb, commitment_hash
            )

            # 4. 只消费承诺 Cell 的模板需要租户补资，钱包签署并提交目标领取。
            request = self._read_tlc_claim_request(
                wallet, channel_id, commitment_outpoint, payment_hash, amount, preimage
            )
            template = request["content"]["transaction"]
            assert template["outputs"][-1]["type"] is None
            assert template["outputs_data"][-1] == "0x"
            assert int(template["outputs"][-1]["capacity"], 16) == amount < 61 * CKB
            for outpoint in (alice_reserve, operator_reserve):
                assert (
                    ckb.get_live_cell(outpoint["index"], outpoint["tx_hash"])["status"]
                    == "live"
                )
            max_fee = 10_000
            funded = fund_ckb_claim(
                self, template, alice_reserve, reserve, alice_lock, alice_key, fee=1000
            )
            assert time.time_ns() // 1_000_000 < int(
                request["expires_at_ms"], 16
            ), request
            accepted = wallet.call(
                "claim",
                channel_id=channel_id,
                request_id=request["request_id"],
                transaction=funded,
                destination=alice_lock,
                funding_input=alice_reserve,
                max_fee=max_fee,
            )
            assert accepted["status"]["type"] == "Applied", accepted

            # 5. 用实际确认的交易核对目标原像、租户净到账和运营方 Cell。
            claim = self._confirmed_tlc_claim(
                accepted,
                funded,
                full_delay,
                commitment_outpoint,
                alice_reserve,
                payment_hash,
                amount,
                preimage,
            )
            chain = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)
            net, fee = chain.net_amounts(claim, commitment_outpoint, [alice_lock])
            assert 0 < fee <= max_fee, fee
            assert net == [amount - fee], (net, fee)
            alice_outputs = [
                output for output in claim["outputs"] if output["lock"] == alice_lock
            ]
            assert (
                len(alice_outputs) == 1
                and int(alice_outputs[0]["capacity"], 16) == reserve + amount - fee
            )
            assert (
                ckb.get_live_cell(
                    operator_reserve["index"], operator_reserve["tx_hash"]
                )["status"]
                == "live"
            )
            self.logger.info(
                "LSP-WATCHTOWER-05 claim=%s tenant_net_shannons=%d fee_shannons=%d operator_reserve=live",
                claim["hash"],
                net[0],
                fee,
            )
