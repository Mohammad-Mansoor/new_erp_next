import json
import os
import re
import shutil
import subprocess
import textwrap
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.api.pos_exchange.service import lookup_replacement_item
from jahan_kodak.api.pos_exchange.validators import validate_new_items


class TestPOSExchangeValidation(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self._orig_user = frappe.session.user
		frappe.set_user("Administrator")
		self._created_items = []
		self._created_profiles = []
		self._orig_neg_stock = frappe.db.get_single_value("Stock Settings", "allow_negative_stock")
		self.company = frappe.db.get_value("Company", {}, "name")
		self.warehouse = frappe.db.get_value(
			"Warehouse", {"company": self.company, "is_group": 0, "disabled": 0}, "name"
		)
		self.item_group = (
			frappe.db.get_value("Item Group", {"is_group": 0}, "name")
			or frappe.db.get_value("Item Group", {}, "name")
		)
		self.uom = frappe.db.get_value("UOM", {"name": "Nos"}, "name") or frappe.db.get_value("UOM", {}, "name")
		self.price_list = (
			frappe.db.get_value("Price List", {"selling": 1, "enabled": 1}, "name")
			or frappe.db.get_value("Price List", {}, "name")
		)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", self._orig_neg_stock)
		for profile_name in reversed(self._created_profiles):
			if frappe.db.exists("POS Profile", profile_name):
				frappe.delete_doc("POS Profile", profile_name, force=1, ignore_permissions=True)
		for item_code in reversed(self._created_items):
			if frappe.db.exists("Item", item_code):
				frappe.delete_doc("Item", item_code, force=1, ignore_permissions=True)
		frappe.set_user(self._orig_user)
		super().tearDown()

	def _make_item(
		self,
		code,
		item_name=None,
		*,
		is_stock_item=1,
		disabled=0,
		is_sales_item=1,
		has_variants=0,
		barcode=None,
	):
		if frappe.db.exists("Item", code):
			frappe.delete_doc("Item", code, force=1, ignore_permissions=True)

		doc = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": code,
				"item_name": item_name or code,
				"item_group": self.item_group,
				"stock_uom": self.uom,
				"is_stock_item": is_stock_item,
				"is_sales_item": is_sales_item,
				"has_variants": has_variants,
				"disabled": disabled,
			}
		)
		if barcode:
			doc.append("barcodes", {"barcode": barcode})
		doc.insert(ignore_permissions=True)
		if disabled:
			frappe.db.set_value("Item", code, "disabled", 1, update_modified=False)
		self._created_items.append(code)
		# Clear barcode scan cache so fresh tests never see stale Redis cache
		if barcode:
			frappe.cache().delete_value(f"erpnext:barcode_scan:{barcode}")
		frappe.cache().delete_value(f"erpnext:barcode_scan:{code}")
		return doc

	def _make_pos_profile(self, name, *, hide_unavailable_items=0, allowed_item_groups=None):
		if frappe.db.exists("POS Profile", name):
			frappe.delete_doc("POS Profile", name, force=1, ignore_permissions=True)

		mop = (
			frappe.db.get_value(
				"Mode of Payment Account",
				{"company": self.company, "default_account": ["is", "set"]},
				"parent",
			)
			or "Cash"
		)
		write_off_account = frappe.db.get_value(
			"Account", {"company": self.company, "is_group": 0, "root_type": "Expense"}, "name"
		)
		write_off_cost_center = frappe.db.get_value(
			"Cost Center", {"company": self.company, "is_group": 0}, "name"
		)
		doc = frappe.get_doc(
			{
				"doctype": "POS Profile",
				"name": name,
				"company": self.company,
				"warehouse": self.warehouse,
				"selling_price_list": self.price_list,
				"currency": frappe.db.get_value("Company", self.company, "default_currency") or "AFN",
				"hide_unavailable_items": hide_unavailable_items,
				"write_off_account": write_off_account,
				"write_off_cost_center": write_off_cost_center,
				"payments": [{"mode_of_payment": mop, "default": 1}],
			}
		)
		for grp in allowed_item_groups or []:
			doc.append("item_groups", {"item_group": grp})
		doc.insert(ignore_permissions=True)
		self._created_profiles.append(name)
		return doc

	def test_lookup_nonexistent_and_empty_code(self):
		empty_res = lookup_replacement_item("   ")
		self.assertFalse(empty_res["ok"])
		self.assertEqual(empty_res["reason"], "empty")

		random_code = "RND-NONEXISTENT-99887766"
		frappe.cache().delete_value(f"erpnext:barcode_scan:{random_code}")
		res = lookup_replacement_item(random_code)
		self.assertFalse(res["ok"])
		self.assertEqual(res["reason"], "not_found")
		self.assertIn(random_code, res["message"])

	def test_lookup_zero_stock_and_in_stock_with_barcode_and_hide_unavailable(self):
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 0)
		profile = self._make_pos_profile("_Test Exchange Profile HideUnavail", hide_unavailable_items=1)
		barcode_val = "QR-TEST-EXCH-001"
		self._make_item(
			"_TEST-EXCH-ZERO",
			"Test Exchange Zero Stock",
			is_stock_item=1,
			barcode=barcode_val,
		)

		# Zero stock via item_code must return clear out_of_stock (NOT not_found even when hide_unavailable_items=1)
		with patch(
			"erpnext.accounts.doctype.pos_invoice.pos_invoice.get_stock_availability",
			return_value=(0.0, 1, 0),
		):
			res_code = lookup_replacement_item("_TEST-EXCH-ZERO", pos_profile=profile.name)
			self.assertFalse(res_code["ok"])
			self.assertEqual(res_code["reason"], "out_of_stock")
			self.assertEqual(res_code["item_code"], "_TEST-EXCH-ZERO")
			self.assertIn("out of stock", res_code["message"].lower())
			self.assertIn(self.warehouse, res_code["message"])

			# Zero stock via barcode/QR must also return out_of_stock
			res_bc = lookup_replacement_item(barcode_val, pos_profile=profile.name)
			self.assertFalse(res_bc["ok"])
			self.assertEqual(res_bc["reason"], "out_of_stock")
			self.assertEqual(res_bc["item_code"], "_TEST-EXCH-ZERO")

			# Same-item return in SAME warehouse offsets stock so same-item exchange is allowed
			res_same_wh = lookup_replacement_item(
				barcode_val,
				pos_profile=profile.name,
				return_warehouse=self.warehouse,
				return_items_map=json.dumps({"_TEST-EXCH-ZERO": 1}),
			)
			self.assertTrue(res_same_wh["ok"])
			self.assertEqual(res_same_wh["effective_available_qty"], 1.0)

			# Same-item return in DIFFERENT warehouse must still reject as out_of_stock
			res_diff_wh = lookup_replacement_item(
				barcode_val,
				pos_profile=profile.name,
				return_warehouse="Other Warehouse - XX",
				return_items_map=json.dumps({"_TEST-EXCH-ZERO": 1}),
			)
			self.assertFalse(res_diff_wh["ok"])
			self.assertEqual(res_diff_wh["reason"], "out_of_stock")

		# Positive stock succeeds and returns available_qty
		with patch(
			"erpnext.accounts.doctype.pos_invoice.pos_invoice.get_stock_availability",
			return_value=(5.0, 1, 0),
		):
			res_ok = lookup_replacement_item(barcode_val, pos_profile=profile.name)
			self.assertTrue(res_ok["ok"])
			self.assertEqual(res_ok["item_code"], "_TEST-EXCH-ZERO")
			self.assertEqual(res_ok["available_qty"], 5.0)
			self.assertEqual(res_ok["warehouse"], self.warehouse)

		# Negative stock allowed bypasses zero-stock rejection
		with patch(
			"erpnext.accounts.doctype.pos_invoice.pos_invoice.get_stock_availability",
			return_value=(0.0, 1, 1),
		):
			res_neg = lookup_replacement_item(barcode_val, pos_profile=profile.name)
			self.assertTrue(res_neg["ok"])
			self.assertEqual(res_neg["is_negative_stock_allowed"], 1)

	def test_lookup_disabled_nonsales_and_service_items(self):
		profile = self._make_pos_profile("_Test Exchange Profile Flags")
		self._make_item("_TEST-EXCH-DIS", "Disabled Item", disabled=1)
		self._make_item("_TEST-EXCH-NOSALE", "Non Sales Item", is_sales_item=0)
		self._make_item("_TEST-EXCH-SRV", "Service Item", is_stock_item=0)

		res_dis = lookup_replacement_item("_TEST-EXCH-DIS", pos_profile=profile.name)
		self.assertFalse(res_dis["ok"])
		self.assertEqual(res_dis["reason"], "disabled")
		self.assertIn("disabled", res_dis["message"].lower())

		res_ns = lookup_replacement_item("_TEST-EXCH-NOSALE", pos_profile=profile.name)
		self.assertFalse(res_ns["ok"])
		self.assertEqual(res_ns["reason"], "not_sales_item")

		with patch(
			"erpnext.accounts.doctype.pos_invoice.pos_invoice.get_stock_availability",
			return_value=(0.0, 0, 0),
		):
			res_srv = lookup_replacement_item("_TEST-EXCH-SRV", pos_profile=profile.name)
			self.assertTrue(res_srv["ok"])
			self.assertEqual(res_srv["is_stock_item"], 0)

	def test_validate_new_items_rejects_bad_codes_and_allows_valid(self):
		self._make_item("_TEST-VAL-OK", "Valid Item")
		self._make_item("_TEST-VAL-DIS", "Disabled Item", disabled=1)
		self._make_item("_TEST-VAL-NS", "Non Sales Item", is_sales_item=0)

		# Valid passes
		validate_new_items([{"item_code": "_TEST-VAL-OK", "qty": 1}])

		# Nonexistent raises ValidationError with readable message
		with self.assertRaises(frappe.ValidationError) as ctx:
			validate_new_items([{"item_code": "RND-NO-SUCH-ITEM-99", "qty": 1}])
		self.assertIn("does not exist", str(ctx.exception).lower())

		# Disabled raises ValidationError
		with self.assertRaises(frappe.ValidationError) as ctx:
			validate_new_items([{"item_code": "_TEST-VAL-DIS", "qty": 1}])
		self.assertIn("disabled", str(ctx.exception).lower())

		# Non-sales raises ValidationError
		with self.assertRaises(frappe.ValidationError) as ctx:
			validate_new_items([{"item_code": "_TEST-VAL-NS", "qty": 1}])
		self.assertIn("sales item", str(ctx.exception).lower())

		# Zero qty raises ValidationError
		with self.assertRaises(frappe.ValidationError):
			validate_new_items([{"item_code": "_TEST-VAL-OK", "qty": 0}])

	def test_lookup_compatible_without_get_product_bundle_stock_availability(self):
		"""Regression test for ERPNext 15.125.0 where get_product_bundle_stock_availability was removed."""
		import erpnext.accounts.doctype.pos_invoice.pos_invoice as pos_invoice_mod

		service_path = os.path.join(
			frappe.get_app_path("jahan_kodak"),
			"api",
			"pos_exchange",
			"service.py",
		)
		with open(service_path, encoding="utf-8") as f:
			self.assertNotIn("get_product_bundle_stock_availability", f.read())

		profile = self._make_pos_profile("_Test Exchange Profile v15_125")
		self._make_item("_TEST-EXCH-V125", "Test Compat Item")

		had_attr = hasattr(pos_invoice_mod, "get_product_bundle_stock_availability")
		orig_attr = getattr(pos_invoice_mod, "get_product_bundle_stock_availability", None)
		try:
			if had_attr:
				delattr(pos_invoice_mod, "get_product_bundle_stock_availability")
			with patch.object(pos_invoice_mod, "get_stock_availability", return_value=(4.0, 1, 0)):
				res = lookup_replacement_item("_TEST-EXCH-V125", pos_profile=profile.name)
			self.assertTrue(res["ok"])
			self.assertEqual(res["item_code"], "_TEST-EXCH-V125")
			self.assertEqual(res["available_qty"], 4.0)
		finally:
			if had_attr:
				setattr(pos_invoice_mod, "get_product_bundle_stock_availability", orig_attr)

	def test_frontend_exchange_ui_zindex_scanning_and_error_feedback(self):
		node_bin = shutil.which("node")
		if not node_bin:
			self.skipTest("node binary not available in PATH")

		app_path = frappe.get_app_path("jahan_kodak")
		exchange_js = os.path.join(app_path, "public", "js", "pos_exchange_ui.js")
		workflow_js = os.path.join(app_path, "public", "js", "pos_single_key_workflow.js")

		# 1. Syntax checks
		for path in (exchange_js, workflow_js):
			proc = subprocess.run([node_bin, "--check", path], capture_output=True, text=True, check=False)
			self.assertEqual(proc.returncode, 0, f"Syntax check failed for {path}: {proc.stderr}")

		with open(exchange_js, encoding="utf-8") as f:
			ex_src = f.read()

		# 2. Overlay z-index must be below Frappe modals/alerts (1040/1050) and above navbar (1020/1030)
		m = re.search(r"\.pos-exchange-overlay\s*\{[^}]*z-index:\s*(\d+)", ex_src, flags=re.S)
		self.assertIsNotNone(m, "Could not find .pos-exchange-overlay z-index rule")
		z_val = int(m.group(1))
		self.assertGreater(z_val, 1030)
		self.assertLess(z_val, 1040)

		# 3. No single-quoted template literal '${__(' regressions
		self.assertNotIn("'<tr><td colspan=\"7\" class=\"text-center text-muted\">${__", ex_src)
		self.assertNotIn("'<tr><td colspan=\"5\" class=\"text-center text-muted\">${__", ex_src)

		# 4. pos_single_key_workflow.js must check blocking modals BEFORE Exchange overlay
		with open(workflow_js, encoding="utf-8") as f:
			wf_src = f.read()
		self.assertLess(
			wf_src.index("$('.modal:visible').length > 0"),
			wf_src.index("$('.pos-exchange-overlay:visible')"),
		)

		# 5. Runtime Node.js test of barcode/QR scan, Enter key, zero-stock, random code, stock cap, error unlock, payload contract
		harness = textwrap.dedent(
			f"""
			const fs = require("fs");
			const assert = require("assert");
			const vm = require("vm");

			// Minimal interactive jQuery/DOM harness for POSExchangeUI
			const docListeners = {{}};
			const alerts = [];
			const sounds = [];
			const calls = [];
			let nextLookupResponse = null;
			let nextLookupError = false;
			let focusCount = 0;

			function makeJq(state = {{}}) {{
				const obj = {{
					_isJq: true,
					_val: state.val ?? "",
					_disabled: false,
					_classes: new Set(state.classes || []),
					_html: "",
					_text: "",
					_handlers: {{}},
					_children: state.children || {{}},
					length: 1,
					find(sel) {{
						if (!this._children[sel]) this._children[sel] = makeJq();
						return this._children[sel];
					}},
					append() {{ return this; }},
					empty() {{ this._html = ""; return this; }},
					html(h) {{ if (h === undefined) return this._html; this._html = h; return this; }},
					text(t) {{ if (t === undefined) return this._text; this._text = t; return this; }},
					val(v) {{ if (v === undefined) return this._val; this._val = v; return this; }},
					prop(k, v) {{ if (k === "disabled") {{ if (v === undefined) return this._disabled; this._disabled = !!v; }} return this; }},
					focus() {{ focusCount += 1; return this; }},
					show() {{ return this; }},
					hide() {{ return this; }},
					css() {{ return this; }},
					remove() {{ return this; }},
					addClass(cls) {{ cls.split(/\\s+/).filter(Boolean).forEach((c) => this._classes.add(c)); return this; }},
					removeClass(cls) {{ cls.split(/\\s+/).filter(Boolean).forEach((c) => this._classes.delete(c)); return this; }},
					hasClass(cls) {{ return this._classes.has(cls); }},
					toggleClass(cls, cond) {{ if (cond) this._classes.add(cls); else this._classes.delete(cls); return this; }},
					on(ev, selOrFn, maybeFn) {{
						const fn = typeof selOrFn === "function" ? selOrFn : maybeFn;
						const key = typeof selOrFn === "string" ? ev + ":" + selOrFn : ev;
						this._handlers[key] = fn;
						return this;
					}},
					each() {{ return this; }},
					click() {{ return this; }},
				}};
				return obj;
			}}

			const rootEl = makeJq();
			const headEl = makeJq();
			const bodyEl = makeJq();

			function $(sel) {{
				if (sel && sel._isJq) return sel;
				if (sel === "head") return headEl;
				if (sel === "body") return bodyEl;
				if (typeof sel === "string" && sel.startsWith("#jk-pos-exchange-style")) return {{ length: 0 }};
				if (typeof sel === "string" && sel.trim().startsWith("<div class=\\"pos-exchange-overlay")) return rootEl;
				return makeJq();
			}}

			const sandbox = {{
				console,
				setTimeout: (fn) => {{ fn(); return 1; }},
				clearTimeout: () => {{}},
				__: (s, args) => {{
					if (!Array.isArray(args)) return s;
					return s.replace(/\\{{(\\d+)\\}}/g, (_, i) => String(args[Number(i)] ?? ""));
				}},
				format_currency: (v) => String(v),
				document: {{
					addEventListener(ev, fn) {{ docListeners[ev] = fn; }},
					removeEventListener(ev, fn) {{ if (docListeners[ev] === fn) delete docListeners[ev]; }},
				}},
				$,
				frappe: {{
					provide(ns) {{
						let cur = sandbox;
						for (const p of ns.split(".")) {{
							cur[p] = cur[p] || {{}};
							cur = cur[p];
						}}
					}},
					utils: {{
						get_random: () => "IDEMPOTENCY-KEY-1234",
						escape_html: (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;"),
						play_sound: (s) => sounds.push(s),
					}},
					show_alert: (opts) => alerts.push(opts),
					call(opts) {{
						calls.push(opts);
						if (opts.method === "jahan_kodak.api.pos_exchange.service.get_remaining_returnable_qty") {{
							opts.callback && opts.callback({{ message: {{ "ORIG-001": 1 }} }});
							return;
						}}
						if (opts.method === "jahan_kodak.api.pos_exchange.service.lookup_replacement_item") {{
							if (nextLookupError) {{
								opts.error && opts.error({{ _server_messages: JSON.stringify([JSON.stringify({{ message: "Server timeout" }})]) }});
							}} else {{
								opts.callback && opts.callback({{ message: nextLookupResponse }});
							}}
							return;
						}}
						if (opts.method === "jahan_kodak.api.pos_exchange.service.calculate_exchange") {{
							opts.callback && opts.callback({{ message: {{
								return_total: 0,
								replacement_total: 150,
								difference: 150,
								settlement_type: "customer_pays",
								currency: "AFN",
								payment_required: true,
								payment_methods: [{{ mode_of_payment: "Cash", default: 1 }}],
								default_mode_of_payment: "Cash",
								replacement_items_preview: [],
							}} }});
						}}
					}},
				}},
			}};
			sandbox.window = sandbox;

			vm.runInNewContext(fs.readFileSync({exchange_js!r}, "utf8"), sandbox, {{ filename: "pos_exchange_ui.js" }});

			const ui = new sandbox.jahan_kodak.POSExchangeUI({{
				original_invoice: {{
					name: "POS-INV-001",
					customer: "Cust",
					currency: "AFN",
					pos_profile: "Orig Profile",
					set_warehouse: "Main WH",
					items: [{{ item_code: "ORIG-001", item_name: "Orig Item", qty: 1, rate: 100, warehouse: "Main WH" }}],
				}},
				current_pos_profile: "Branch Profile",
			}});

			const $input = rootEl.find("#replacement-item-search");
			const $feedback = rootEl.find("#replacement-search-feedback");
			assert.ok(typeof docListeners["scan"] === "function", "Hardware barcode/QR scan listener must be attached");
			assert.ok(typeof $input._handlers["keypress"] === "function", "Enter keypress handler must be attached");

			// 1. Hardware barcode/QR scan of random nonexistent code
			nextLookupError = false;
			nextLookupResponse = {{ ok: false, reason: "not_found", message: "Item or barcode 'XYZ999' was not found." }};
			focusCount = 0;
			docListeners["scan"]({{ detail: {{ scanCode: "XYZ999" }} }});
			assert.strictEqual(ui.state.replacement_items.length, 0);
			assert.strictEqual($feedback.hasClass("is-visible"), true);
			assert.strictEqual($input._disabled, false, "Input must be re-enabled after not_found");
			assert.strictEqual(focusCount > 0, true, "Input must refocus for next scan");
			const lastLookupCall = calls.filter((c) => c.method.endsWith("lookup_replacement_item")).pop();
			assert.strictEqual(lastLookupCall.args.pos_profile, "Branch Profile", "Must use current_pos_profile, not original profile");

			// 2. Manual Enter search of zero-stock item
			nextLookupResponse = {{ ok: false, reason: "out_of_stock", message: "Item 'ZERO-1' is out of stock (Available quantity: 0 in warehouse 'Main WH')." }};
			$input.val("ZERO-1");
			$input._handlers["keypress"].call($input, {{
				which: 13,
				preventDefault() {{}},
				stopPropagation() {{}},
				stopImmediatePropagation() {{}},
			}});
			assert.strictEqual(ui.state.replacement_items.length, 0);
			assert.strictEqual($feedback.hasClass("is-visible"), true);
			assert.strictEqual($feedback.hasClass("is-error"), true);
			assert.strictEqual($input._disabled, false);

			// 3. Hardware scan of valid in-stock item (stock=2): 1st and 2nd scan succeed, 3rd scan blocked as insufficient stock
			nextLookupResponse = {{
				ok: true,
				item_code: "OK-001",
				item_name: "Camera Lens",
				available_qty: 2,
				is_stock_item: 1,
				is_negative_stock_allowed: 0,
				warehouse: "Main WH",
			}};
			docListeners["scan"]({{ detail: {{ scanCode: "QR-OK-001" }} }});
			assert.strictEqual(ui.state.replacement_items.length, 1);
			assert.strictEqual(ui.state.replacement_items[0].qty, 1);
			assert.strictEqual($feedback.hasClass("is-visible"), false, "Valid scan clears previous error banner");

			docListeners["scan"]({{ detail: {{ scanCode: "QR-OK-001" }} }});
			assert.strictEqual(ui.state.replacement_items[0].qty, 2);

			// 3rd scan exceeds available stock (2) -> blocked with clear error
			docListeners["scan"]({{ detail: {{ scanCode: "QR-OK-001" }} }});
			assert.strictEqual(ui.state.replacement_items[0].qty, 2, "Qty must not exceed available stock");
			assert.strictEqual($feedback.hasClass("is-visible"), true);
			assert.strictEqual($feedback.hasClass("is-error"), true);

			// 4. Server error during lookup must NOT leave input disabled
			nextLookupError = true;
			docListeners["scan"]({{ detail: {{ scanCode: "ERR-001" }} }});
			assert.strictEqual($input._disabled, false, "Input must unlock on server error");

			// 5. Payload contract check for idempotency.py (no extra keys leaked into new_items!)
			const payload = ui.get_payload();
			assert.strictEqual(
				JSON.stringify(payload.new_items),
				JSON.stringify([{{ item_code: "OK-001", qty: 2 }}])
			);

			// 6. Close cleans up scan listener
			ui.close();
			assert.strictEqual(docListeners["scan"], undefined, "close() must remove document scan listener");

			console.log("POS_EXCHANGE_UI_RUNTIME_CHECKS_PASSED");
			"""
		)

		run_proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)
		self.assertEqual(
			run_proc.returncode,
			0,
			f"POSExchangeUI runtime checks failed:\nSTDOUT:\n{run_proc.stdout}\nSTDERR:\n{run_proc.stderr}",
		)
		self.assertIn("POS_EXCHANGE_UI_RUNTIME_CHECKS_PASSED", run_proc.stdout)
