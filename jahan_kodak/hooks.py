app_name = "jahan_kodak"
app_title = "Jahan Kodak"
app_publisher = "Jahan Kodak"
app_description = "ERPNext customization for Jahan Kodak"
app_email = "info@jahankodak.local"
app_license = "mit"

# Apps
# ------------------

# required_apps = []

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "jahan_kodak",
# 		"logo": "/assets/jahan_kodak/logo.png",
# 		"title": "Jahan Kodak",
# 		"route": "/jahan_kodak",
# 		"has_permission": "jahan_kodak.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

app_include_js = [
	"/assets/jahan_kodak/js/pos_quick_return_v2.js",
	"/assets/jahan_kodak/js/ceo_sidebar_link.js",
]

extend_bootinfo = "jahan_kodak.api.ceo_dashboard.permissions.extend_bootinfo"

page_js = {
    "point-of-sale": [
        "public/js/pos_quick_return_v2.js",
        "public/js/pos_exchange_ui.js",
        "public/js/pos_single_key_workflow.js",
        "public/js/pos_discount_toggle.js",
        "public/js/pos_recent_order_cashier_filter.js",
        "public/js/pos_cart_item_code.js"
    ]
}

# include js in doctype views
doctype_js = {
    "Item": "public/js/item.js",
    "Purchase Receipt": "public/js/purchase_receipt_bulk_print.js",
    "Purchase Invoice": "public/js/purchase_invoice_bulk_print.js"
}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "jahan_kodak/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

jinja = {
	"methods": [
		"jahan_kodak.item_utils.get_barcode_svg",
		"jahan_kodak.item_utils.get_qr_code_base64"
	]
}

doc_events = {
	"Item": {
		"before_insert": "jahan_kodak.item_utils.auto_generate_barcode"
	},
	"POS Invoice": {
		"before_validate": "jahan_kodak.branch_accounting.doc_events.set_pos_invoice_branch",
		"on_submit": "jahan_kodak.api.realtime_pos.auto_consolidate_pos_invoice"
	},
	"Sales Invoice": {
		"before_validate": "jahan_kodak.branch_accounting.doc_events.set_sales_invoice_branch"
	},
	"Purchase Receipt": {
		"before_validate": "jahan_kodak.branch_accounting.doc_events.set_warehouse_inferred_branch",
		"on_submit": "jahan_kodak.purchase_receipt_utils.update_selling_rates"
	},
	"Purchase Invoice": {
		"before_validate": "jahan_kodak.branch_accounting.doc_events.set_warehouse_inferred_branch"
	},
	"Delivery Note": {
		"before_validate": "jahan_kodak.branch_accounting.doc_events.set_warehouse_inferred_branch"
	},
	"Stock Reconciliation": {
		"before_validate": "jahan_kodak.branch_accounting.doc_events.set_warehouse_inferred_branch"
	},
	"CEO Dashboard Access": {
		"on_update": "jahan_kodak.api.ceo_dashboard.permissions.clear_dashboard_boot_cache"
	},
	"Custom Role": {
		"on_update": "jahan_kodak.api.ceo_dashboard.permissions.clear_dashboard_boot_cache",
		"on_trash": "jahan_kodak.api.ceo_dashboard.permissions.clear_dashboard_boot_cache"
	}
}

# Installation
# ------------

# before_install = "jahan_kodak.install.before_install"
# after_install = "jahan_kodak.install.after_install"
after_migrate = [
	"jahan_kodak.purchase_receipt_utils.setup_custom_fields",
	"jahan_kodak.branch_accounting.setup.setup_branch_accounting",
]

# Uninstallation
# ------------

# before_uninstall = "jahan_kodak.uninstall.before_uninstall"
# after_uninstall = "jahan_kodak.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "jahan_kodak.utils.before_app_install"
# after_app_install = "jahan_kodak.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "jahan_kodak.utils.before_app_uninstall"
# after_app_uninstall = "jahan_kodak.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "jahan_kodak.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

override_doctype_class = {
	"POS Closing Entry": "jahan_kodak.api.realtime_pos.CustomPOSClosingEntry",
	"Stock Entry": "jahan_kodak.branch_accounting.overrides.BranchAwareStockEntry",
	"Payment Entry": "jahan_kodak.branch_accounting.overrides.BranchAwarePaymentEntry",
}

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------
# Isolated biometric attendance polling, synchronization, and D4 retention jobs.
# - Phase 2 LAN polling (Local Branch only, * * * * *): per-device `poll_interval_minutes`
#   is enforced inside `scheduled_poll_lan_devices()` with jitter tolerance and lightweight
#   idle-minute checks; newly staged punches also trigger immediate Cloud delivery.
# - Phase 3 Branch sync & Cloud Inbox ticks (* * * * *): each tick strictly validates
#   `Attendance Sync Config.enabled` and `server_role` before touching Redis or queues
#   (dormant <1 ms fast-exit when disabled or running on the opposite role).
# - Phase 3 D4 retention (daily): prunes payload_json on old terminal Synced/Processed rows
#   and deletes old Run Logs while preserving lifetime event_id & payload_hash deduplication.
scheduler_events = {
	"cron": {
		"* * * * *": [
			"jahan_kodak.biometric.scheduler.scheduled_poll_lan_devices",
			"jahan_kodak.biometric.sync_scheduler.scheduled_branch_sync_tick",
			"jahan_kodak.biometric.sync_scheduler.scheduled_cloud_inbox_tick",
		],
	},
	"daily": [
		"jahan_kodak.biometric.sync_scheduler.scheduled_log_retention",
	],
}

# Testing
# -------

# before_tests = "jahan_kodak.install.before_tests"

# Overriding Methods
# ------------------------------

override_whitelisted_methods = {
	"erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry.get_pos_invoices": "jahan_kodak.api.realtime_pos.get_pos_invoices_for_closing",
	"erpnext.selling.page.point_of_sale.point_of_sale.get_past_order_list": "jahan_kodak.api.pos_recent_orders.get_past_order_list",
}
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "jahan_kodak.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
before_request = ["jahan_kodak.custom_sku.apply_patch"]
# after_request = ["jahan_kodak.utils.after_request"]

# Job Events
# ----------
before_job = ["jahan_kodak.custom_sku.apply_patch"]
# after_job = ["jahan_kodak.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"jahan_kodak.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []

JK_SYNC_DOCTYPES = [
    "Branch Sync Config",
    "Branch Sync Outbox",
    "Branch Sync Inbox",
    "Cloud Branch Master",
    "Cloud Rename Log",
    "Cloud Stock Sync Log",
    "Customer Merge Log",
    "Local Stock Sync Log",
]

JK_SYNC_CUSTOM_FIELDS = [
    "Customer-customer_sync_id",
    "User-branch_id",
    "Warehouse-branch_id",
    "POS Invoice-custom_pos_opening_entry",
]

fixtures = [
    {
        "dt": "Custom Field",
        "filters": [
            ["module", "!=", "Jahan Kodak Sync"],
            ["dt", "not in", JK_SYNC_DOCTYPES],
            ["name", "not in", JK_SYNC_CUSTOM_FIELDS],
        ],
        "or_filters": [
            ["module", "=", "Jahan Kodak"],
            ["is_system_generated", "=", 0],
            [
                "name",
                "in",
                [
                    "Purchase Order-cargo_company",
                    "Purchase Order-cargo_tracking_number",
                    "Purchase Order-expected_arrival_date",
                ],
            ],
        ],
    },
    "Client Script",
    "Server Script",
    {
        "dt": "Property Setter",
        "filters": [
            ["module", "!=", "Jahan Kodak Sync"],
            ["doc_type", "not in", JK_SYNC_DOCTYPES],
        ],
        "or_filters": [
            ["module", "=", "Jahan Kodak"],
            ["is_system_generated", "=", 0],
        ],
    },
    "Print Format",
    "Custom DocPerm",
    "Workflow",
    "Workflow State",
    "Workflow Action Master",
    {"dt": "Number Card", "filters": [["module", "=", "Jahan Kodak"]]},
    {"dt": "Dashboard Chart", "filters": [["module", "=", "Jahan Kodak"]]},
    {"dt": "Dashboard", "filters": [["module", "=", "Jahan Kodak"]]},
    {"dt": "Workspace", "filters": [["module", "=", "Jahan Kodak"]]}
]
