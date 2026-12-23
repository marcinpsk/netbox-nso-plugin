# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""Explicit and foreign BGP peer ownership behavior through real Django models.

The in-tab add workflow creates owned intent through one exact graph plan. Direct native
events remain foreign and do not acquire or retire ownership. The adapter HTTP call is the
only mocked boundary.
"""

from __future__ import annotations

from unittest.mock import patch

from dcim.models import Device, DeviceRole, DeviceType, Manufacturer
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from ipam.models import ASN, RIR, IPAddress
from netbox_routing.models import BGPPeer, BGPRouter, BGPScope

from netbox_nso_plugin.models import NSOBGPPeerState, NSODeviceManagement, NSOInstance
from netbox_nso_plugin.ownership_grants import OwnershipGrant

from ._candidate_render_case import ACCEPTED_AT
from ._link_case import mark_link_served
from ._outbox_case import enqueue, entries, make_managed, state_of, without_commit_drain
from ._ownership_case import acquire_bgp_router, acquire_overlay
from .mixins import IntentPushDeliveryMixin, IntentPushResetMixin, _CascadeFlushMixin


def _find_pushed_peer(router_list, addr):
    """Locate a peer entry by address in a pushed BGP router_list snapshot."""
    for router in router_list:
        for scope in router.get("scopes", []):
            for peer in scope.get("peers", []):
                if peer.get("peer_address") == addr:
                    return peer
    return None


def _make_device(suffix="gf"):
    mfg, _ = Manufacturer.objects.get_or_create(name=f"BgpGfMfg{suffix}", slug=f"bgpgfmfg{suffix}")
    dt, _ = DeviceType.objects.get_or_create(manufacturer=mfg, model=f"BgpGfDev{suffix}", slug=f"bgpgfdev{suffix}")
    role, _ = DeviceRole.objects.get_or_create(name=f"BgpGfRole{suffix}", slug=f"bgpgfrole{suffix}")
    from dcim.models import Site

    site, _ = Site.objects.get_or_create(name=f"BgpGfSite{suffix}", slug=f"bgpgfsite{suffix}")
    return Device.objects.create(name=f"bgp-gf-{suffix}", device_type=dt, role=role, site=site)


class BgpGreenfieldBase(IntentPushDeliveryMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.device = _make_device("main")
        cls.rir, _ = RIR.objects.get_or_create(name="GF-RIR", slug="gf-rir")
        cls.asn = ASN.objects.create(asn=65100, rir=cls.rir)
        cls.remote_asn = ASN.objects.create(asn=65200, rir=cls.rir)
        cls.inst, _ = NSOInstance.objects.get_or_create(
            name="bgp-gf-inst", defaults={"adapter_instance_id": "bgp-gf-inst"}
        )

    def _mgmt(self, device=None, adapter_device_id=99):
        device = device or self.device
        management, created = NSODeviceManagement.objects.get_or_create(
            device=device,
            defaults={
                "nso_instance": self.inst,
                "nso_device_name": "bgp-gf-dev",
                "adapter_device_id": adapter_device_id,
            },
        )
        if created and adapter_device_id is not None:
            mark_link_served(management, source_epoch=None)
        return management

    def _router(self, device=None, asn=None):
        device = device or self.device
        asn = asn or self.asn
        return BGPRouter.objects.create(
            assigned_object_type=ContentType.objects.get_for_model(Device),
            assigned_object_id=device.pk,
            asn=asn,
            name=str(asn.asn),
        )

    def _scope(self, router, vrf=None):
        return BGPScope.objects.create(router=router, vrf=vrf)

    def _ip(self, addr="10.0.0.2/32"):
        return IPAddress.objects.create(address=addr)

    def _create_peer(self, scope, ip, remote_as=None, **kwargs):
        """Create a BGPPeer inside the on-commit capture, patching the adapter boundary."""
        with (
            patch("netbox_nso_plugin.adapter_client.put_bgp_intent") as mock_put,
            self.captureOnCommitCallbacks(execute=True),
        ):
            peer = BGPPeer.objects.create(
                scope=scope, peer=ip, name=None, remote_as=remote_as or self.remote_asn, enabled=True, **kwargs
            )
        return peer, mock_put


class TestBgpPeerGreenfieldCreate(BgpGreenfieldBase):
    def test_owned_peer_address_families_are_loaded_in_one_query(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from netbox_routing.models import BGPAddressFamily, BGPPeerAddressFamily

        from netbox_nso_plugin.delivery import render

        management = self._mgmt()
        scope = self._scope(self._router())
        address_family = BGPAddressFamily.objects.create(scope=scope, address_family="ipv4-unicast")
        acquire_bgp_router(management, scope.router)
        peer_type = ContentType.objects.get_for_model(BGPPeer)
        for host in (31, 32):
            peer, _push = self._create_peer(
                scope,
                self._ip(f"198.18.0.{host}/32"),
            )
            acquire_overlay(
                NSOBGPPeerState,
                management=management,
                asn_str=str(self.asn.asn),
                peer_address_str=f"198.18.0.{host}",
                bgp_peer=peer,
                status="accepted",
            )
            BGPPeerAddressFamily.objects.create(
                assigned_object_type=peer_type,
                assigned_object_id=peer.pk,
                address_family=address_family,
                enabled=True,
            )

        with CaptureQueriesContext(connection) as captured:
            render("bgp", self.device.pk, management.adapter_device_id)

        table = BGPPeerAddressFamily._meta.db_table
        address_family_queries = [
            query["sql"]
            for query in captured.captured_queries
            if query["sql"].startswith("SELECT") and f'FROM "{table}"' in query["sql"]
        ]
        self.assertEqual(len(address_family_queries), 1, address_family_queries)

    def test_state_save_without_writer_does_not_load_management(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes
        from netbox_nso_plugin.signals import _on_bgp_peer_state_save, suppress_intent_push

        mgmt = self._mgmt()
        state = NSOBGPPeerState(
            management=mgmt,
            asn_str="65100",
            vrf_name="",
            peer_address_str="198.18.0.31",
        )
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("create"),
            saves=(
                planned_save(
                    state,
                    force_insert=True,
                    natural_key=("management", "asn_str", "vrf_name", "peer_address_str"),
                ),
            ),
        )
        with renderer_mirror_writes(plan) as writer, suppress_intent_push():
            writer.save(state, force_insert=True)
        state = NSOBGPPeerState.objects.only("pk", "management_id").get(pk=state.pk)

        with CaptureQueriesContext(connection) as captured:
            _on_bgp_peer_state_save(sender=NSOBGPPeerState, instance=state)

        self.assertEqual(captured.captured_queries, [])

    def test_foreign_native_create_does_not_acquire_or_push(self):
        self._mgmt()
        scope = self._scope(self._router())
        ip = self._ip("10.0.0.2/32")
        _peer, mock_put = self._create_peer(scope, ip)

        self.assertFalse(NSOBGPPeerState.objects.exists())
        mock_put.assert_not_called()

    def test_peer_on_unmanaged_device_is_noop(self):
        # No NSODeviceManagement for this device → no overlay, no push.
        other = _make_device("unmanaged")
        scope = self._scope(self._router(device=other))
        ip = self._ip("10.0.0.9/32")
        _peer, mock_put = self._create_peer(scope, ip)
        self.assertFalse(NSOBGPPeerState.objects.filter(peer_address_str="10.0.0.9").exists())
        mock_put.assert_not_called()

    def test_foreign_native_edit_does_not_repush_owned_overlay(self):
        mgmt = self._mgmt()
        scope = self._scope(self._router())
        ip = self._ip("10.0.0.3/32")
        peer, _ = self._create_peer(scope, ip)
        state = acquire_overlay(
            NSOBGPPeerState,
            management=mgmt,
            asn_str="65100",
            vrf_name="",
            peer_address_str="10.0.0.3",
            bgp_peer=peer,
            status="accepted",
        )
        with (
            patch("netbox_nso_plugin.adapter_client.put_bgp_intent") as mock_put,
            self.captureOnCommitCallbacks(execute=True),
        ):
            peer.local_as = self.asn
            peer.save()
        state.refresh_from_db()
        self.assertEqual(state.status, "accepted")
        mock_put.assert_not_called()

    def test_edit_brownfield_peer_not_force_owned(self):
        """Editing a brownfield-adopted (imported, unowned) peer must NOT force-own it.

        The change surfaces via the 3-way reconcile as 'changed' for an explicit Accept —
        it is never auto-promoted to accepted or pushed. Guards the greenfield-only rule in
        the native save handler (without the foreign-write rule, this edit would promote
        imported→accepted and push)."""
        from netbox_nso_plugin.intent_state import footprint_for_instance, intent_transaction
        from netbox_nso_plugin.signals import suppress_intent_push

        mgmt = self._mgmt()
        scope = self._scope(self._router())
        ip = self._ip("10.0.0.5/32")
        # Simulate brownfield adoption: peer + imported overlay materialized under suppression
        # (exactly how the reconciler creates them), so no greenfield ownership is taken.
        peer = BGPPeer(scope=scope, peer=ip, name=None, remote_as=self.remote_asn, enabled=True)
        with suppress_intent_push(), intent_transaction(footprint_for_instance(peer)):
            peer.save(force_insert=True)
            NSOBGPPeerState.objects.create(
                management=mgmt,
                asn_str="65100",
                vrf_name="",
                peer_address_str="10.0.0.5",
                status="imported",
                bgp_peer=peer,
            )

        with (
            patch("netbox_nso_plugin.adapter_client.put_bgp_intent") as mock_put,
            self.captureOnCommitCallbacks(execute=True),
        ):
            peer.ttl = 5  # an operator edit (not suppressed)
            peer.save()

        state = NSOBGPPeerState.objects.get(management=mgmt, peer_address_str="10.0.0.5")
        self.assertEqual(state.status, "imported")  # left brownfield, not force-owned
        mock_put.assert_not_called()  # unowned → no intent push

    def test_greenfield_key_matches_reconcile_no_duplicate(self):
        """The greenfield overlay key must equal reconcile's, so a later reconcile of the
        same peer reuses the one overlay (no duplicate) and preserves the accepted status."""
        mgmt = self._mgmt()
        ip = self._ip("10.0.0.2/32")
        from netbox_nso_plugin.views import NSOBgpPeerCreateView

        with patch("netbox_nso_plugin.adapter_client.put_bgp_intent"), self.captureOnCommitCallbacks(execute=True):
            NSOBgpPeerCreateView._create_peer(
                self.device,
                {
                    "local_asn": self.asn,
                    "peer": ip,
                    "remote_as": self.remote_asn,
                    "peer_local_as": self.asn,
                    "enabled": True,
                    "address_families": ["ipv4-unicast"],
                },
            )
        self.assertEqual(NSOBGPPeerState.objects.filter(management=mgmt).count(), 1)

        from netbox_nso_plugin.bgp_reconciler import _reconcile_bgp_config

        payload = {
            "device_id": self.device.pk,
            "routers": [
                {
                    "asn": "65100",
                    "router_id": None,
                    "scopes": [
                        {
                            "vrf": "",
                            "address_families": ["ipv4-unicast"],
                            "peers": [
                                {
                                    "peer_address": "10.0.0.2",
                                    "enabled": True,
                                    "remote_as": "65200",
                                    "address_families": [{"af": "ipv4-unicast", "enabled": True}],
                                }
                            ],
                            "peer_groups": [],
                        }
                    ],
                }
            ],
        }
        _reconcile_bgp_config(self.device, payload)
        # Still exactly one overlay for this key, and the operator's accepted ownership survived.
        rows = NSOBGPPeerState.objects.filter(
            management=mgmt, asn_str="65100", vrf_name="", peer_address_str="10.0.0.2"
        )
        self.assertEqual(rows.count(), 1)
        self.assertIn(rows.first().status, ("accepted", "deploying", "in_sync", "apply_failed"))


class TestBgpPeerGreenfieldDelete(BgpGreenfieldBase):
    def test_foreign_native_delete_detaches_overlay_without_push(self):
        mgmt = self._mgmt()
        scope = self._scope(self._router())
        ip = self._ip("10.0.0.2/32")
        peer, _ = self._create_peer(scope, ip)
        state = NSOBGPPeerState.objects.create(
            management=mgmt,
            asn_str="65100",
            vrf_name="",
            peer_address_str="10.0.0.2",
            bgp_peer=peer,
            status="imported",
        )

        with (
            patch("netbox_nso_plugin.adapter_client.put_bgp_intent") as mock_put,
            self.captureOnCommitCallbacks(execute=True),
        ):
            peer.delete()

        state.refresh_from_db()
        self.assertIsNone(state.bgp_peer_id)
        mock_put.assert_not_called()

    def test_single_accept_refuses_an_unlinked_peer_state(self):
        mgmt = self._mgmt()
        state = NSOBGPPeerState.objects.create(
            management=mgmt,
            asn_str="65100",
            vrf_name="",
            peer_address_str="198.18.0.4",
            status="changed",
        )
        from users.models import User

        self.client.force_login(User.objects.create_user("bgp-single-accept-admin", is_superuser=True))
        url = reverse("plugins:netbox_nso_plugin:routing_accept_bgp_peer", kwargs={"pk": state.pk})

        response = self.client.post(url)

        self.assertEqual(response.status_code, 302)
        state.refresh_from_db()
        self.assertEqual(state.status, "changed")
        self.assertIsNone(state.accepted_at)

    def test_bulk_accept_refuses_an_unlinked_peer_state(self):
        mgmt = self._mgmt()
        state = NSOBGPPeerState.objects.create(
            management=mgmt,
            asn_str="65100",
            vrf_name="",
            peer_address_str="198.18.0.5",
            status="changed",
        )
        from users.models import User

        self.client.force_login(User.objects.create_user("bgp-bulk-accept-admin", is_superuser=True))
        url = reverse("plugins:netbox_nso_plugin:routing_bulk_accept_bgp_peers", kwargs={"device_pk": self.device.pk})

        response = self.client.post(url)

        self.assertEqual(response.status_code, 302)
        state.refresh_from_db()
        self.assertEqual(state.status, "changed")
        self.assertIsNone(state.accepted_at)


class TestBgpIncompleteSnapshotDrain(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.device, self.mgmt = make_managed("bgp-blocked-snapshot", 9911)
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes

        self.state = NSOBGPPeerState(
            management=self.mgmt,
            asn_str="65100",
            vrf_name="",
            peer_address_str="198.18.0.4",
            status="in_sync",
            accepted_at=ACCEPTED_AT,
        )
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("create"),
            saves=(
                planned_save(
                    self.state,
                    force_insert=True,
                    natural_key=("management", "asn_str", "vrf_name", "peer_address_str"),
                ),
            ),
        )
        with renderer_mirror_writes(plan) as writer:
            writer.save(self.state, force_insert=True)
        with without_commit_drain(), transaction.atomic():
            enqueue(self.device, "bgp")

    def test_real_outbox_drain_records_and_dissolves_an_incomplete_snapshot(self):
        from netbox_nso_plugin import drain

        with patch("netbox_nso_plugin.adapter_client.put_bgp_intent") as mock_put:
            drain.drain_intent_outbox()

            self.mgmt.refresh_from_db()
            error = self.mgmt.intent_push_errors["bgp"]
            outbox_state = state_of(self.device, "bgp")
            attempted_at = outbox_state.last_drain_attempted_at
            self.assertIsNotNone(attempted_at)
            self.assertEqual(entries(self.device, "bgp", unconsumed=True), [])

            drain.drain_intent_outbox()
            drain.drain_intent_outbox()
            self.assertEqual(entries(self.device, "bgp", unconsumed=True), [])

        mock_put.assert_not_called()
        self.mgmt.refresh_from_db()
        self.assertEqual(self.mgmt.intent_push_errors["bgp"], error)
        self.assertEqual(error["code"], "validation_error")
        self.assertEqual(error["detail"]["state_id"], self.state.pk)
        outbox_state = state_of(self.device, "bgp")
        self.assertIsNone(outbox_state.push_seq)
        self.assertEqual(outbox_state.last_error_code, "validation_error")
        self.assertEqual(outbox_state.last_drain_attempted_at, attempted_at)


class TestBgpPeerDeleteAfterOwnership(BgpGreenfieldBase):
    def test_foreign_delete_leaves_owned_overlay_unlinked_without_sending(self):
        mgmt = self._mgmt()
        scope = self._scope(self._router())
        ip = self._ip("198.18.0.4/32")
        peer, _mock_put = self._create_peer(scope, ip)
        state = acquire_overlay(
            NSOBGPPeerState,
            management=mgmt,
            asn_str="65100",
            vrf_name="",
            peer_address_str="198.18.0.4",
            bgp_peer=peer,
            status="in_sync",
        )

        with (
            patch("netbox_nso_plugin.adapter_client.put_bgp_intent") as mock_put,
            self.captureOnCommitCallbacks(execute=True),
        ):
            peer.delete()

        state.refresh_from_db()
        self.assertIsNone(state.bgp_peer_id)
        mock_put.assert_not_called()


class TestBgpPeerAddView(BgpGreenfieldBase):
    """The in-tab "Add BGP peer" form/view: a POST builds the router→scope→peer→AF graph,
    owns an accepted overlay and pushes — end-to-end through the real HTTP view + signals."""

    def _login_superuser(self):
        from users.models import User

        self.client.force_login(User.objects.create_user("bgpgfadmin", is_superuser=True))

    def test_add_peer_reuses_retained_unowned_router_state(self):
        from netbox_nso_plugin.models import NSOBGPRouterState

        mgmt = self._mgmt()
        state = NSOBGPRouterState.objects.create(
            management=mgmt, asn_str=str(self.asn.asn), router_id="198.18.0.1", status="imported"
        )
        ip = self._ip("198.18.0.7/32")
        self._login_superuser()
        url = reverse("plugins:netbox_nso_plugin:bgp_peer_add", kwargs={"device_pk": self.device.pk})
        with (
            patch("netbox_nso_plugin.adapter_client.put_bgp_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                url,
                {
                    "local_asn": self.asn.pk,
                    "peer": ip.pk,
                    "remote_as": self.remote_asn.pk,
                    "address_families": ["ipv4-unicast"],
                    "enabled": "on",
                },
            )
        self.assertEqual(response.status_code, 302)
        state.refresh_from_db()
        peer = BGPPeer.objects.get(peer=ip)
        self.assertEqual(state.bgp_router_id, peer.scope.router_id)
        self.assertEqual(state.router_id, str(peer.scope.router.router_id or ""))
        self.assertEqual(state.status, "accepted")
        self.assertIsNotNone(state.accepted_at)
        self.assertEqual(NSOBGPRouterState.objects.filter(management=mgmt, asn_str=str(self.asn.asn)).count(), 1)

    def test_add_peer_refuses_retained_owned_router_state(self):
        from netbox_routing.models import BGPAddressFamily, BGPPeerAddressFamily

        from netbox_nso_plugin.models import NSOBGPRouterState

        mgmt = self._mgmt()
        router = self._router()
        state = acquire_bgp_router(mgmt, router)
        with without_commit_drain():
            router.delete()
        state.refresh_from_db()
        self.assertIsNone(state.bgp_router_id)
        self.assertEqual(state.status, "accepted")
        ip = self._ip("198.18.0.8/32")
        self._login_superuser()
        models = (
            BGPRouter,
            BGPScope,
            BGPPeer,
            BGPAddressFamily,
            BGPPeerAddressFamily,
            NSOBGPRouterState,
            NSOBGPPeerState,
        )
        before = [model.objects.count() for model in models]
        url = reverse("plugins:netbox_nso_plugin:bgp_peer_add", kwargs={"device_pk": self.device.pk})
        response = self.client.post(
            url,
            {
                "local_asn": self.asn.pk,
                "peer": ip.pk,
                "remote_as": self.remote_asn.pk,
                "address_families": ["ipv4-unicast"],
                "enabled": "on",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["form"].non_field_errors(),
            ["Resolve the existing BGP router state for this ASN before adding a peer."],
        )
        self.assertEqual([model.objects.count() for model in models], before)
        state.refresh_from_db()
        self.assertIsNone(state.bgp_router_id)
        self.assertEqual(state.status, "accepted")

    def _post_peer(self, ip):
        url = reverse("plugins:netbox_nso_plugin:bgp_peer_add", kwargs={"device_pk": self.device.pk})
        return self.client.post(
            url,
            {
                "local_asn": self.asn.pk,
                "peer": ip.pk,
                "remote_as": self.remote_asn.pk,
                "address_families": ["ipv4-unicast"],
                "enabled": "on",
            },
        )

    def test_add_peer_reuses_retained_unowned_peer_and_router_states(self):
        from netbox_nso_plugin.models import NSOBGPRouterState

        mgmt = self._mgmt()
        router_state = NSOBGPRouterState.objects.create(
            management=mgmt, asn_str=str(self.asn.asn), router_id="198.18.0.1", status="imported"
        )
        peer_state = NSOBGPPeerState.objects.create(
            management=mgmt, asn_str=str(self.asn.asn), peer_address_str="198.18.0.9", status="imported"
        )
        ip = self._ip("198.18.0.9/32")
        self._login_superuser()
        with (
            patch("netbox_nso_plugin.adapter_client.put_bgp_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self._post_peer(ip)
        self.assertEqual(response.status_code, 302)
        peer = BGPPeer.objects.get(peer=ip)
        router_state.refresh_from_db()
        peer_state.refresh_from_db()
        self.assertEqual(router_state.bgp_router_id, peer.scope.router_id)
        self.assertEqual(peer_state.bgp_peer_id, peer.pk)
        self.assertEqual((peer.remote_as_id, peer.enabled), (self.remote_asn.pk, True))
        self.assertEqual(peer_state.status, "accepted")
        self.assertIsNotNone(peer_state.accepted_at)
        self.assertEqual(NSOBGPPeerState.objects.filter(management=mgmt).count(), 1)

    def test_add_peer_refuses_retained_owned_peer_state(self):
        mgmt = self._mgmt()
        peer_state = acquire_overlay(
            NSOBGPPeerState,
            management=mgmt,
            asn_str=str(self.asn.asn),
            peer_address_str="198.18.0.10",
            status="accepted",
        )
        ip = self._ip("198.18.0.10/32")
        self._login_superuser()
        models = (BGPRouter, BGPScope, BGPPeer, NSOBGPPeerState)
        before = [model.objects.count() for model in models]
        response = self._post_peer(ip)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["form"].non_field_errors(),
            ["Resolve the existing BGP peer state for this address before adding a peer."],
        )
        self.assertEqual([model.objects.count() for model in models], before)
        peer_state.refresh_from_db()
        self.assertIsNone(peer_state.bgp_peer_id)
        self.assertEqual(peer_state.status, "accepted")

    def test_add_peer_builds_graph_owns_and_pushes(self):
        mgmt = self._mgmt()
        ip = self._ip("10.0.0.7/32")
        self._login_superuser()

        url = reverse("plugins:netbox_nso_plugin:bgp_peer_add", kwargs={"device_pk": self.device.pk})
        with (
            patch("netbox_nso_plugin.adapter_client.put_bgp_intent") as mock_put,
            self.captureOnCommitCallbacks(execute=True),
        ):
            resp = self.client.post(
                url,
                {
                    "local_asn": self.asn.pk,
                    "peer": ip.pk,
                    "remote_as": self.remote_asn.pk,
                    "peer_local_as": self.asn.pk,
                    "ttl": 3,
                    "address_families": ["ipv4-unicast"],
                    "enabled": "on",
                },
            )
        self.assertEqual(resp.status_code, 302)

        # router → scope → peer graph, matching the reconciler's identity.
        router = BGPRouter.objects.get(
            assigned_object_type=ContentType.objects.get_for_model(Device),
            assigned_object_id=self.device.pk,
            asn=self.asn,
        )
        scope = BGPScope.objects.get(router=router, vrf__isnull=True)
        peer = BGPPeer.objects.get(scope=scope, peer=ip)
        # WS-A per-peer fields must land on the model (ttl + local-as).
        self.assertEqual(peer.ttl, 3)
        self.assertEqual(peer.local_as_id, self.asn.pk)
        self.assertTrue(peer.enabled)
        # A default IPv4-unicast AF is created so the neighbor actually activates.
        from netbox_routing.models import BGPPeerAddressFamily

        self.assertTrue(
            BGPPeerAddressFamily.objects.filter(
                assigned_object_type=ContentType.objects.get_for_model(BGPPeer),
                assigned_object_id=peer.pk,
                address_family__address_family="ipv4-unicast",
            ).exists()
        )
        # Accepted overlay owned + push scheduled.
        state = NSOBGPPeerState.objects.get(management=mgmt, asn_str="65100", vrf_name="", peer_address_str="10.0.0.7")
        self.assertEqual(state.status, "accepted")
        self.assertEqual(state.bgp_peer_id, peer.pk)
        mock_put.assert_called()

    def test_add_peer_prefills_existing_local_asn(self):
        """GET pre-fills the local-ASN from a BGPRouter the device already has."""
        self._mgmt()
        self._router()  # existing BGPRouter for self.device with self.asn
        self._login_superuser()
        url = reverse("plugins:netbox_nso_plugin:bgp_peer_add", kwargs={"device_pk": self.device.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["form"].fields["local_asn"].initial, self.asn.pk)
        self.assertIn(
            "The next <strong>Apply</strong> writes the change to the device.", " ".join(resp.content.decode().split())
        )

    def test_add_peer_requires_permission(self):
        """An authenticated user without change_nsodevicemanagement is denied (403)."""
        from users.models import User

        self._mgmt()
        self.client.force_login(User.objects.create_user("bgpgfnoperm"))
        url = reverse("plugins:netbox_nso_plugin:bgp_peer_add", kwargs={"device_pk": self.device.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

    def test_add_peer_also_requires_the_netbox_routing_permission(self):
        """This view is a door into ANOTHER app: it mints a BGPRouter→BGPScope→BGPPeer graph
        in netbox_routing. Gating it on the NSO permission alone turned that permission into
        a back-door grant to create routing objects — a user who may manage NSO devices but
        was never given netbox_routing rights could still create BGP peers.
        """
        from core.models import ObjectType
        from netbox_routing.models import BGPPeer
        from users.models import ObjectPermission, User

        from netbox_nso_plugin.models import NSODeviceManagement

        self._mgmt()
        user = User.objects.create_user("bgpgfnsoonly")
        nso_perm = ObjectPermission.objects.create(name="bgpgf-change-mgmt", actions=["change"])
        nso_perm.object_types.add(ObjectType.objects.get_for_model(NSODeviceManagement))
        nso_perm.users.add(user)
        self.client.force_login(user)
        url = reverse("plugins:netbox_nso_plugin:bgp_peer_add", kwargs={"device_pk": self.device.pk})

        self.assertEqual(self.client.get(url).status_code, 403, "the NSO permission alone must not open this view")

        routing_perm = ObjectPermission.objects.create(name="bgpgf-add-peer", actions=["add"])
        routing_perm.object_types.add(ObjectType.objects.get_for_model(BGPPeer))
        routing_perm.users.add(user)
        self.client.force_login(User.objects.get(pk=user.pk))  # drop the cached permission set

        self.assertEqual(self.client.get(url).status_code, 403, "peer permission alone must not mint its graph")

        from netbox_routing.models import BGPAddressFamily, BGPPeerAddressFamily

        routing_perm.object_types.add(
            *(
                ObjectType.objects.get_for_model(model)
                for model in (BGPRouter, BGPScope, BGPAddressFamily, BGPPeerAddressFamily)
            )
        )
        self.client.force_login(User.objects.get(pk=user.pk))

        self.assertEqual(self.client.get(url).status_code, 200, "both permissions together must open it")


class TestBgpPeerAddViewPushCarriesAf(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    """The greenfield push MUST carry the peer's address-family activation.

    Regression for a write-ordering bug device-caught on ra1.lab: the Add-BGP-peer view
    creates the ``BGPPeer`` (whose post_save fires the intent push) and only THEN attaches
    its address-families. In production the view runs OUTSIDE any transaction, so
    ``_schedule_intent_push`` runs the push INLINE at ``BGPPeer.create()`` time — before the
    AF rows exist — and the pushed intent carried an empty ``address_families``. The
    bgp-reconciler then writes a neighbor with no ``address-family ipv4 unicast``: the
    session comes up but negotiates no AF (an inert peer). Brownfield never hit this — the
    reconciler materialises peer + AFs together under ``suppress_intent_push`` before any
    push.

    This runs as a ``TransactionTestCase`` on purpose. A plain ``TestCase`` MASKS the bug:
    its per-test atomic wrapper makes ``connection.in_atomic_block`` True, so the push is
    deferred to ``on_commit`` and fires AFTER the AFs land. ``TransactionTestCase`` has no
    ambient atomic block, mirroring the real HTTP request — the push fires inline, exactly
    where the bug lives. The fix wraps ``_create_peer``'s graph build in
    ``transaction.atomic()`` so the push defers to ``on_commit`` (after the AFs).
    """

    def setUp(self):
        super().setUp()
        from users.models import User

        self.device = _make_device("txn")
        self.rir, _ = RIR.objects.get_or_create(name="GF-RIR-txn", slug="gf-rir-txn")
        self.asn = ASN.objects.create(asn=65100, rir=self.rir)
        self.remote_asn = ASN.objects.create(asn=65200, rir=self.rir)
        self.inst, _ = NSOInstance.objects.get_or_create(
            name="bgp-gf-inst-txn", defaults={"adapter_instance_id": "bgp-gf-inst-txn"}
        )
        self.mgmt = NSODeviceManagement.objects.create(
            device=self.device, nso_instance=self.inst, nso_device_name="bgp-gf-dev-txn", adapter_device_id=99
        )
        mark_link_served(self.mgmt, source_epoch=None)
        self.ip = IPAddress.objects.create(address="10.0.0.2/32")
        self.client.force_login(User.objects.create_user("bgpgftxnadmin", is_superuser=True))

    def test_push_carries_peer_address_family(self):
        url = reverse("plugins:netbox_nso_plugin:bgp_peer_add", kwargs={"device_pk": self.device.pk})
        with patch("netbox_nso_plugin.adapter_client.put_bgp_intent") as mock_put:
            resp = self.client.post(
                url,
                {
                    "local_asn": self.asn.pk,
                    "peer": self.ip.pk,
                    "remote_as": self.remote_asn.pk,
                    "peer_local_as": self.asn.pk,
                    "ttl": 3,
                    "address_families": ["ipv4-unicast"],
                    "enabled": "on",
                },
            )
        self.assertEqual(resp.status_code, 302)
        mock_put.assert_called()
        # The LAST push is the snapshot the adapter stores + applies. Its peer must carry
        # the ipv4-unicast AF, else the neighbor commits inert on-device.
        _adapter_id, router_list = mock_put.call_args.args
        peer_entry = _find_pushed_peer(router_list, "10.0.0.2")
        self.assertIsNotNone(peer_entry, "peer missing from pushed intent")
        self.assertEqual(
            peer_entry["address_families"],
            [{"af": "ipv4-unicast", "enabled": True}],
            "greenfield push dropped the peer's address-family → inert neighbor on-device",
        )
