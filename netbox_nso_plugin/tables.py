# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
import django_tables2 as tables
from django.utils.html import format_html
from netbox.tables import NetBoxTable, columns

from .models import (
    NSODerivedIntentTemplate,
    NSODeviceManagement,
    NSOInstance,
    NSOInterfaceState,
    NSOLinkRole,
    NSOLinkRoleAssignment,
    NSOPlatformNedMapping,
)

# Semantic Bootstrap colors for a device's last_sync_status badge (no gray-on-gray). Any status
# not listed here (a never-synced/in-progress state, or a newly-added one) intentionally falls
# back to 'info' (blue) via .get(value, "info") below — a neutral, readable "unclassified" colour
# rather than an unreadable gray. Add a mapping here to give a new status its own colour.
_SYNC_STATUS_COLOR = {"succeeded": "success", "failed": "danger", "partial": "warning"}


class NSODerivedIntentTemplateTable(NetBoxTable):
    """Table for database-managed interface-description templates."""

    sentinel = tables.Column(linkify=True)
    enabled = columns.BooleanColumn()

    class Meta(NetBoxTable.Meta):
        model = NSODerivedIntentTemplate
        fields = ("pk", "id", "sentinel", "template", "enabled", "actions")
        default_columns = ("sentinel", "template", "enabled")


class NSOPlatformNedMappingTable(NetBoxTable):
    """Table for listing Platform→NED mappings."""

    platform = tables.Column(linkify=True)
    ned_id = tables.Column(verbose_name="NED ID")

    class Meta(NetBoxTable.Meta):
        model = NSOPlatformNedMapping
        fields = ("pk", "id", "platform", "ned_id", "actions")
        default_columns = ("platform", "ned_id")


class NSOInstanceTable(NetBoxTable):
    """Table for listing NSOInstance records."""

    name = tables.Column(linkify=True)
    adapter_instance_id = tables.Column()
    is_default = columns.BooleanColumn(verbose_name="Default")

    class Meta(NetBoxTable.Meta):
        model = NSOInstance
        fields = ("pk", "id", "name", "adapter_instance_id", "is_default", "actions")
        default_columns = ("name", "adapter_instance_id", "is_default")


class NSODeviceManagementTable(NetBoxTable):
    """Table for listing NSODeviceManagement records."""

    device = tables.Column(linkify=True)
    nso_instance = tables.Column(linkify=True)
    nso_device_name = tables.Column()
    last_sync_at = columns.DateTimeColumn()
    # Rendered for an empty status too: the link state outranks a status the adapter never reported.
    last_sync_status = tables.Column(empty_values=())

    class Meta(NetBoxTable.Meta):
        model = NSODeviceManagement
        fields = (
            "pk",
            "id",
            "device",
            "nso_instance",
            "nso_device_name",
            "manage_description",
            "manage_enabled",
            "auto_apply",
            "last_sync_at",
            "last_sync_status",
            "actions",
        )
        default_columns = (
            "device",
            "nso_instance",
            "nso_device_name",
            "last_sync_at",
            "last_sync_status",
        )

    def render_last_sync_status(self, value, record):
        """Render last_sync_status as a semantic badge.

        For 'partial', list the stale surfaces in a tooltip so the operator sees what
        went stale without opening the tab.
        """
        # A broken adapter link outranks the status: last_sync_status is the adapter's record
        # of an EARLIER sync, so rendering it for an unreachable/unmapped device shows a green
        # badge for a device the plugin can no longer reach.
        if record.adapter_link_error:
            return format_html(
                '<span class="badge text-bg-danger" title="{}">Adapter link failed</span>',
                record.adapter_link_error,
            )
        if record.link_owed:
            return format_html('<span class="badge text-bg-info">{}</span>', "Adapter link pending")
        if not value:
            return "—"
        css = "badge text-bg-" + _SYNC_STATUS_COLOR.get(value, "info")
        if value == "partial":
            css += " text-dark"  # yellow badge needs dark text for contrast
            if record.degraded_surfaces:
                return format_html(
                    '<span class="{}" title="Stale surfaces (NSO read failed): {}">{}</span>',
                    css,
                    ", ".join(record.degraded_surfaces),
                    value,
                )
        return format_html('<span class="{}">{}</span>', css, value)


class NSOInterfaceStateTable(NetBoxTable):
    """Table for listing NSOInterfaceState records.

    NSOInterfaceState is sync-managed (no edit view); actions limited to delete + changelog.
    """

    device = tables.Column(accessor="interface__device", linkify=True, verbose_name="Device")
    interface = tables.Column(linkify=True)
    attribute = tables.Column()
    status = tables.TemplateColumn(
        template_code='{% include "netbox_nso_plugin/categories/_state_badge.html" with state=record %}',
        orderable=False,
    )
    nso_value = tables.Column()
    last_sync_at = columns.DateTimeColumn()
    accepted_at = columns.DateTimeColumn()
    last_apply_at = columns.DateTimeColumn()
    actions = columns.ActionsColumn(actions=("delete", "changelog"))

    def configure(self, request):
        """Project the rows this request renders once, so the state badge reads no execution evidence per row."""
        from django_tables2.data import TableData
        from django_tables2.rows import BoundRows

        from .refusal_display import project_rows

        super().configure(request)
        if "export" not in request.GET:
            rows = self.page.object_list
            rows.data = project_rows(rows.data)
            return
        # An export renders every row of the ordered queryset, not the page.
        self.data = TableData.from_data(project_rows(self.data.data))
        self.data.set_table(self)
        self.rows = BoundRows(data=self.data, table=self, pinned_data=self.pinned_data)

    class Meta(NetBoxTable.Meta):
        model = NSOInterfaceState
        fields = (
            "pk",
            "id",
            "device",
            "interface",
            "attribute",
            "status",
            "nso_value",
            "last_sync_at",
            "accepted_at",
            "last_apply_at",
            "actions",
        )
        default_columns = (
            "device",
            "interface",
            "attribute",
            "status",
            "nso_value",
            "last_sync_at",
        )


class NSOLinkRoleTable(NetBoxTable):
    """Table for listing configurable link roles."""

    name = tables.Column(linkify=True)
    link_type = tables.Column()
    igp = tables.Column(verbose_name="IGP")
    assign_ipv4 = columns.BooleanColumn(verbose_name="IPv4")
    assign_ipv6 = columns.BooleanColumn(verbose_name="IPv6")
    enabled = columns.BooleanColumn()

    class Meta(NetBoxTable.Meta):
        model = NSOLinkRole
        fields = (
            "pk",
            "id",
            "name",
            "slug",
            "link_type",
            "assign_ipv4",
            "assign_ipv6",
            "igp",
            "enabled",
            "description",
            "actions",
        )
        default_columns = ("name", "link_type", "assign_ipv4", "assign_ipv6", "igp", "enabled")


class NSOLinkRoleAssignmentTable(NetBoxTable):
    """Table for listing link-role assignments (role ← cable or interface)."""

    role = tables.Column(linkify=True)
    cable = tables.Column(linkify=True)
    interface = tables.Column(linkify=True)

    class Meta(NetBoxTable.Meta):
        model = NSOLinkRoleAssignment
        fields = ("pk", "id", "role", "cable", "interface", "actions")
        default_columns = ("role", "cable", "interface")
