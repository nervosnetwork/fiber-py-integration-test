"""托管结算待签请求发出后才充值的回归测试。"""

import time

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH
from framework.helper.channel_settlement import ChannelSettlement
from framework.helper.fiber_ops import calculate_payment_hash, wait_for_result
from framework.helper.settlement_witness import CKB
from test_cases.fiber.devnet.watch_tower._hosted_wallet import (
    HostedWallet,
    _sighash_dep,
    fund_ckb_claim,
    rpc,
    sign_wallet_funding,
    start_hosted_public_node,
)
from test_cases.fiber.devnet.watch_tower._hosted_watchtower import (
    HostedWatchtowerTestBase,
)


def plain_ckb_cells(ckb, lock):
    def indexer_at_tip():
        tip = ckb.get_indexer_tip()
        return tip is not None and tip["block_hash"] == ckb.get_tip_header()["hash"]

    wait_for_result("CKB 索引器追平链尖", indexer_at_tip)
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


class TestHostedWatchtowerLateFunding(HostedWatchtowerTestBase):
    tmp_path_name = "tmp/hosted-watchtower-late-funding"
    ckb_rpc_port = 27801
    ckb_p2p_port = 27802
    fiber1_rpc_port = 27803
    fiber1_p2p_port = 27804
    fiber2_rpc_port = 27805
    fiber2_p2p_port = 27806
    extra_fiber_rpc_port = 27820
    extra_fiber_p2p_port = 27830

    # TEST-MAP: LSP-WATCHTOWER-07
    def test_hosted_wallet_tops_up_after_claim_request(self):
        """
        1. 建立托管 CKB 通道，将租户开通道后余下的纯 CKB 转出，为运营方保留独立 Cell。
        2. 向租户的 1 CKB 持单发票付款，核对对应的入账 TLC 已承诺且尚未到期。
        3. 确认租户无可用纯 CKB 后由 Public T 强关，登记原像，等待目标待签请求。
        4. 确认待签时租户余额仍为零，记录原请求后才充值 100 CKB，并在原期限内提交。
        5. 确认目标领取交易实际消费充值 Cell，核对租户净到账和运营方备用 Cell。
        """
        # 付款节点走普通私有 CKB 通道到 Public T，再走托管私有 CKB 通道到 Alice。
        # 1. 建立通道，转出开通道找零，并为运营方保留独立的手续费 Cell。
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
        recharge_lock = self.get_account_script(self.account1_private_key)
        treasury_lock = self.get_account_script(self.account2_private_key)
        assert all(
            alice_lock != other
            for other in (operator_lock, recharge_lock, treasury_lock)
        )
        reserve = 100 * CKB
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
            change = plain_ckb_cells(ckb, alice_lock)
            assert change, "租户应有待转出的开通道找零"
            sweep_capacity = sum(int(cell["output"]["capacity"], 16) for cell in change)
            sweep_capacity -= 1000
            sweep = {
                "version": "0x0",
                "cell_deps": [_sighash_dep(ckb)],
                "header_deps": [],
                "inputs": [
                    {"previous_output": cell["out_point"], "since": "0x0"}
                    for cell in change
                ],
                "outputs": [
                    {
                        "capacity": hex(sweep_capacity),
                        "lock": treasury_lock,
                        "type": None,
                    }
                ],
                "outputs_data": ["0x"],
                "witnesses": ["0x"] * len(change),
            }
            sweep_hash = ckb.send_transaction(
                sign_wallet_funding(self, sweep, alice_key)
            )
            self._confirmed_wallet_output(sweep_hash, treasury_lock, sweep_capacity)
            operator_hash = self.Ckb_cli.wallet_transfer_by_private_key(
                self.account1_private_key, operator["address"]["testnet"], 100, ckb.url
            )
            operator_reserve = self._confirmed_wallet_output(
                operator_hash, operator_lock, reserve
            )

            # 2. 付款并核对目标入账 TLC 已承诺且可通过原像领取。
            amount = CKB
            preimage = "0x" + "27" * 32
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

            # 3. 查租户唯一出资锁后再强关，登记原像并读取目标待签请求。
            self.node.stop_miner()
            assert plain_ckb_cells(ckb, alice_lock) == [], "强关前租户还有纯 CKB Cell"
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
            request = self._read_tlc_claim_request(
                wallet, channel_id, commitment_outpoint, payment_hash, amount, preimage
            )

            template = request["content"]["transaction"]
            assert template["outputs"][-1]["type"] is None
            assert template["outputs_data"][-1] == "0x"
            assert int(template["outputs"][-1]["capacity"], 16) == amount < 61 * CKB

            # 4. 保留初次请求和期限，确认充值 Cell 后，用其补资并提交原请求。
            assert plain_ckb_cells(ckb, alice_lock) == [], "待签时租户已有纯 CKB Cell"
            request_id = request["request_id"]
            expires_at = int(request["expires_at_ms"], 16)
            observed_at = time.time_ns() // 1_000_000
            assert observed_at < expires_at, request
            recharge_hash = self.Ckb_cli.wallet_transfer_by_private_key(
                self.account1_private_key, alice["address"]["testnet"], 100, ckb.url
            )
            recharge = self._confirmed_wallet_output(recharge_hash, alice_lock, reserve)
            confirmed_at = time.time_ns() // 1_000_000
            assert confirmed_at < expires_at, request_id
            assert [cell["out_point"] for cell in plain_ckb_cells(ckb, alice_lock)] == [
                recharge
            ]
            for outpoint in (commitment_outpoint, recharge, operator_reserve):
                assert (
                    ckb.get_live_cell(outpoint["index"], outpoint["tx_hash"])["status"]
                    == "live"
                ), outpoint
            current = wallet.tenant_rpc(
                "get_watchtower_signing_status", {"channel_id": channel_id}
            )["status"]
            assert current == request, (request_id, current)
            max_fee = 10_000
            funded = fund_ckb_claim(
                self,
                template,
                recharge,
                reserve,
                alice_lock,
                alice_key,
                fee=1000,
            )
            assert time.time_ns() // 1_000_000 < expires_at, request_id
            accepted = wallet.call(
                "claim",
                channel_id=channel_id,
                request_id=request_id,
                transaction=funded,
                destination=alice_lock,
                funding_input=recharge,
                max_fee=max_fee,
            )
            applied_at = time.time_ns() // 1_000_000
            assert accepted["status"]["type"] == "Applied", accepted
            assert applied_at < expires_at, request_id

            # 5. 从链上核对同一领取的真实输入和净到账，运营方备用 Cell 仍为 live。
            claim = self._confirmed_tlc_claim(
                accepted,
                funded,
                full_delay,
                commitment_outpoint,
                recharge,
                payment_hash,
                amount,
                preimage,
            )
            chain = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)
            net, fee = chain.net_amounts(claim, commitment_outpoint, [alice_lock])
            assert 0 < fee <= max_fee, fee
            assert net == [amount - fee], (net, fee)
            alice_outputs = [
                out for out in claim["outputs"] if out["lock"] == alice_lock
            ]
            assert len(alice_outputs) == 1
            assert int(alice_outputs[0]["capacity"], 16) == reserve + amount - fee
            assert (
                ckb.get_live_cell(
                    operator_reserve["index"], operator_reserve["tx_hash"]
                )["status"]
                == "live"
            )
            self.logger.info(
                "LSP-WATCHTOWER-07 request_id=%s issued_window_ms=%d recharge=%s "
                "recharge_confirmed_after_ms=%d applied_after_ms=%d remaining_ms=%d "
                "claim=%s tenant_net_shannons=%d fee_shannons=%d operator_reserve=live",
                request_id,
                expires_at - observed_at,
                recharge_hash,
                confirmed_at - observed_at,
                applied_at - observed_at,
                expires_at - applied_at,
                claim["hash"],
                net[0],
                fee,
            )
