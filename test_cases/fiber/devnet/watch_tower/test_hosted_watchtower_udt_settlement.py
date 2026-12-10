"""托管通道强关后验证 Simple UDT 的领取和 CKB 出资。"""

import time
from pathlib import Path
from tempfile import TemporaryDirectory

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH
from framework.helper.channel_settlement import ChannelSettlement
from framework.helper.fiber_ops import calculate_payment_hash, wait_for_result
from framework.helper.settlement_witness import CKB
from framework.util import (
    ckb_hash_script,
    get_project_root,
    to_big_uint128_le_compatible,
)
from test_cases.fiber.devnet.watch_tower._hosted_wallet import (
    HostedWallet,
    configure_udt_whitelist,
    fund_udt_claim,
    rpc,
    sign_wallet_funding,
    start_hosted_public_node,
)
from test_cases.fiber.devnet.watch_tower._hosted_watchtower import (
    HostedWatchtowerTestBase,
)


class TestHostedWatchtowerUdtSettlement(HostedWatchtowerTestBase):
    tmp_path_name = "tmp/hosted-watchtower-udt-settlement"
    ckb_rpc_port = 27701
    ckb_p2p_port = 27702
    fiber1_rpc_port = 27703
    fiber1_p2p_port = 27704
    fiber2_rpc_port = 27705
    fiber2_p2p_port = 27706
    extra_fiber_rpc_port = 27720
    extra_fiber_p2p_port = 27730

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

    # TEST-MAP: LSP-WATCHTOWER-06
    def test_hosted_wallet_funds_small_udt_tlc_claim(self):
        """
        1. 部署并铸造同种 Simple UDT，建立付款节点到 Public T 的普通通道和 Alice 的托管私有通道，为双方各留一枚纯 CKB Cell。
        2. Alice 先反向付款给 Public T 准备流动性，再由付款节点向 Alice 的 10 单位持单发票付款，核对收款 TLC 已承诺且未到期。
        3. Public T 强关，Alice 向 Watchtower 注册原像，确认通道承诺并出块进入原像领取窗口。
        4. 核对待签模板需要补 CKB，Alice 用 300 CKB Cell 补足 UDT 收款容量和矿工费，由钱包 SDK 验链、签名并提交。
        5. 确认领取交易上链，核对 10 单位 UDT、后继承诺 Cell 容量、Alice 的 CKB 净支出和 Public T 的备用 Cell。
        """
        # 1. 建立同种 Simple UDT 路径：付款节点 → Public T → Alice。
        ckb = self.node.getClient()
        payer = self.fiber1
        issuer_key = self.generate_account(0)
        issuer = self.Ckb_cli.util_key_info_by_private_key(issuer_key)
        asset, udt_dep = self._deploy_simple_udt(ckb, issuer_key, issuer)
        alice_key = self.generate_account(900)
        alice = self.Ckb_cli.util_key_info_by_private_key(alice_key)
        alice_lock = self._wallet_lock(alice)
        for recipient in (self._wallet_lock(payer.get_account()), alice_lock):
            self._mint_simple_udt(
                ckb, udt_dep["out_point"], asset, issuer_key, recipient, 20_000
            )
        payer.stop()
        configure_udt_whitelist(payer, asset, udt_dep)
        payer.start(fnn_log_level=self.fnn_log_level, timeout=30)
        public_t, operator_token = start_hosted_public_node(
            self, self.generate_account(2500), udt=asset, udt_dep=udt_dep
        )
        public_rpc = public_t.get_client().url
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
            {
                "pubkey": public_pubkey,
                "funding_amount": hex(10_000),
                "funding_udt_type_script": asset,
                "public": False,
            }
        )
        self.wait_for_channel_state(payer.get_client(), public_pubkey, "ChannelReady")
        day_ms = 24 * 60 * 60 * 1000
        reserve = 300 * CKB
        operator = public_t.get_account()
        operator_lock = self._wallet_lock(operator)
        assert alice_lock != operator_lock
        with HostedWallet(
            public_t, ckb.url, operator_token, self.hosted_wallet_assets
        ) as wallet:
            wallet.configure_chain(self, udt=asset, udt_dep=udt_dep)
            opened = wallet.call(
                "open",
                timeout=120,
                params={
                    "pubkey": public_pubkey,
                    "public": False,
                    "funding_amount": hex(10_000),
                    "commitment_fee_rate": hex(1000),
                    "commitment_delay_epoch": "0x10000000001",
                    "tlc_expiry_delta": hex(4 * 60 * 60 * 1000),
                    "shutdown_script": alice_lock,
                    "funding_lock_script": alice_lock,
                    "funding_udt_type_script": asset,
                    "external_channel_signer": wallet.status[
                        "channel_open_signer_material"
                    ],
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
            assert channel["funding_udt_type_script"] == asset
            assert int(channel["remote_balance"], 16) == 0, channel
            reserve_hash = self.Ckb_cli.wallet_transfer_by_private_key(
                self.account1_private_key, alice["address"]["testnet"], 300, ckb.url
            )
            alice_reserve = self._confirmed_wallet_output(
                reserve_hash, alice_lock, reserve
            )
            operator_hash = self.Ckb_cli.wallet_transfer_by_private_key(
                self.account1_private_key, operator["address"]["testnet"], 300, ckb.url
            )
            operator_reserve = self._confirmed_wallet_output(
                operator_hash, operator_lock, reserve
            )

            # 2. 反向支付 5000 UDT 准备流动性，再锁定 Alice 的目标 10 UDT。
            prefund = 5000
            prefund_preimage = "0x" + "44" * 32
            prefund_hash = calculate_payment_hash(prefund_preimage, "ckb_hash")
            prefund_invoice = rpc(
                public_rpc,
                "new_invoice",
                [
                    {
                        "amount": hex(prefund),
                        "currency": "Fibd",
                        "expiry": hex(3600),
                        "payment_hash": prefund_hash,
                        "udt_type_script": asset,
                    }
                ],
                token=operator_token,
            )
            now_ms = time.time_ns() // 1_000_000
            wallet.call(
                "authorize_payment",
                channel_id=channel_id,
                terms={
                    "payment_hash": prefund_hash,
                    "hash_algorithm": "ckb_hash",
                    "inbound": False,
                    "amount": prefund,
                    "expires_at_ms": now_ms + 3_600_000,
                    "min_tlc_expiry_delta_ms": 60_000,
                    "max_tlc_expiry_ms": now_ms + 7 * day_ms + 3_600_000,
                },
            )
            reverse = wallet.tenant_rpc(
                "send_payment",
                {
                    "invoice": prefund_invoice["invoice_address"],
                    "max_fee_amount": "0x0",
                    "tlc_expiry_limit": hex(7 * day_ms),
                },
            )
            assert reverse["payment_hash"] == prefund_hash, reverse

            def prefund_invoice_state():
                wallet.call("poll", channel_id=channel_id)
                return rpc(
                    public_rpc,
                    "get_invoice",
                    [{"payment_hash": prefund_hash}],
                    token=operator_token,
                )["status"]

            wait_for_result(
                "Public T 的反向持单收到 UDT",
                lambda: prefund_invoice_state() == "Received",
            )
            wallet.call(
                "authorize_fulfillment",
                channel_id=channel_id,
                payment_hash=prefund_hash,
                preimage=prefund_preimage,
            )
            rpc(
                public_rpc,
                "settle_invoice",
                [{"payment_hash": prefund_hash, "payment_preimage": prefund_preimage}],
                token=operator_token,
            )

            def funded_reverse_balance():
                invoice_status = prefund_invoice_state()
                payment_status = wallet.tenant_rpc(
                    "get_payment", {"payment_hash": prefund_hash}
                )["status"]
                channel = self._hosted_channel(wallet, channel_id)
                return (
                    invoice_status == "Paid"
                    and payment_status == "Success"
                    and int(channel["remote_balance"], 16) == prefund
                    and not channel["pending_tlcs"]
                )

            wait_for_result(
                "反向 UDT 付款完成且 Public T 有可用余额", funded_reverse_balance
            )
            amount = 10
            preimage = "0x" + "66" * 32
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
                    "udt_type_script": asset,
                },
            )
            payment = payer.get_client().send_payment(
                {
                    "invoice": invoice["invoice_address"],
                    "max_fee_amount": hex(100),
                    "tlc_expiry_limit": hex(7 * day_ms),
                }
            )
            assert payment["payment_hash"] == payment_hash, payment

            self._wait_for_inbound_tlc(wallet, channel_id, payment_hash, amount)

            # 3. Public T 广播强关；承诺上链前由 Alice 向 Watchtower 注册原像。
            self.node.stop_miner()
            rpc(
                public_rpc,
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
            commitment_outpoint, commitment, full_delay = (
                self._wait_for_preimage_window(ckb, commitment_hash)
            )
            origin = commitment["outputs"][0]
            origin_data = commitment["outputs_data"][0]
            assert origin["type"] == asset
            origin_amount = int.from_bytes(bytes.fromhex(origin_data[2:]), "little")
            assert origin_amount == 10_000

            # 4. 验证 UDT 收款的容量缺口，使用 Alice 的纯 CKB 钱包输入补资并申请签名。
            request = self._read_tlc_claim_request(
                wallet, channel_id, commitment_outpoint, payment_hash, amount, preimage
            )
            template = request["content"]["transaction"]
            successor, payout = template["outputs"]
            assert successor["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
            assert successor["type"] == payout["type"] == asset
            assert template["outputs_data"] == [
                to_big_uint128_le_compatible(origin_amount - amount),
                to_big_uint128_le_compatible(amount),
            ]
            origin_capacity = int(origin["capacity"], 16)
            assert int(successor["capacity"], 16) == origin_capacity
            # 占用字节数为 capacity 加两份 script 和 16 字节 UDT 数据。
            payout_minimum = (
                8
                + 33
                + len(bytes.fromhex(alice_lock["args"][2:]))
                + 33
                + len(bytes.fromhex(asset["args"][2:]))
                + 16
            ) * CKB
            assert payout_minimum > origin_capacity - int(successor["capacity"], 16)
            for outpoint in (alice_reserve, operator_reserve):
                assert (
                    ckb.get_live_cell(outpoint["index"], outpoint["tx_hash"])["status"]
                    == "live"
                )
            max_fee = 10_000
            funded = fund_udt_claim(
                self, template, alice_reserve, reserve, alice_lock, alice_key, fee=2000
            )
            assert time.time_ns() // 1_000_000 < int(request["expires_at_ms"], 16)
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

            # 5. 对已确认交易核对原像、UDT 数量、承诺容量、矿工费和运营方备用 Cell。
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
            successor, received, change = claim["outputs"]
            assert successor["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
            assert successor["type"] == received["type"] == asset
            assert int(successor["capacity"], 16) == origin_capacity
            assert claim["outputs_data"] == [
                to_big_uint128_le_compatible(origin_amount - amount),
                to_big_uint128_le_compatible(amount),
                "0x",
            ]
            assert received["lock"] == change["lock"] == alice_lock
            assert int(received["capacity"], 16) >= payout_minimum
            assert change["type"] is None
            chain = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)
            net, fee = chain.net_amounts(
                claim, commitment_outpoint, [alice_lock], asset
            )
            assert 0 < fee <= max_fee
            assert net == [-fee], (net, fee)
            assert (
                ckb.get_live_cell(
                    operator_reserve["index"], operator_reserve["tx_hash"]
                )["status"]
                == "live"
            )
            self.logger.info(
                "LSP-WATCHTOWER-06 claim=%s tenant_udt=%d tenant_net_ckb_shannons=%d "
                "fee_shannons=%d remaining_udt=%d commitment_ckb_shannons=%d operator_reserve=live",
                claim["hash"],
                amount,
                net[0],
                fee,
                origin_amount - amount,
                origin_capacity,
            )
