import os
import re
import shutil
import subprocess
import textwrap

import frappe
from frappe.tests.utils import FrappeTestCase


class TestPOSCartItemCode(FrappeTestCase):
	def _get_js_path(self) -> str:
		return os.path.join(
			frappe.get_app_path("jahan_kodak"),
			"public",
			"js",
			"pos_cart_item_code.js",
		)

	def test_hooks_and_asset_wiring(self):
		page_js = frappe.get_hooks("page_js")
		pos_scripts = page_js.get("point-of-sale", [])

		expected_existing = [
			"public/js/pos_quick_return_v2.js",
			"public/js/pos_exchange_ui.js",
			"public/js/pos_single_key_workflow.js",
			"public/js/pos_discount_toggle.js",
			"public/js/pos_recent_order_cashier_filter.js",
		]
		for script in expected_existing:
			self.assertIn(script, pos_scripts)

		self.assertIn("public/js/pos_cart_item_code.js", pos_scripts)

		js_path = self._get_js_path()
		self.assertTrue(os.path.isfile(js_path), f"Missing JS asset: {js_path}")

		with open(js_path, encoding="utf-8") as f:
			src = f.read()

		code_only = re.sub(r"/\*.*?\*/|//[^\n]*", "", src, flags=re.S)

		# Ensure scope stays strictly on Item Cart (not ItemSelector cards, no polling intervals/observers)
		self.assertNotIn("ItemSelector", code_only)
		self.assertNotIn("setInterval", code_only)
		self.assertNotIn("MutationObserver", code_only)

	def test_js_syntax_and_runtime_behavior(self):
		node_bin = shutil.which("node")
		if not node_bin:
			self.skipTest("node binary not available in PATH")

		js_path = self._get_js_path()

		# 1. Syntax check
		syntax_proc = subprocess.run(
			[node_bin, "--check", js_path],
			capture_output=True,
			text=True,
			check=False,
		)
		self.assertEqual(
			syntax_proc.returncode,
			0,
			f"JS syntax check failed: {syntax_proc.stderr}",
		)

		# 2. Behavioral & 200-item stress harness
		harness = textwrap.dedent(
			f"""
			const fs = require("fs");
			const assert = require("assert");
			const vm = require("vm");

			// Minimal deterministic DOM & jQuery harness tailored to ERPNext ItemCart structure
			class El {{
				constructor(tag, attrs = {{}}, text = "") {{
					this.tag = tag.toLowerCase();
					this.attrs = {{ ...attrs }};
					this.children = [];
					this.parent = null;
					this.textContent = text;
					this.rawHtml = "";
				}}
				get classes() {{
					return (this.attrs.class || "").split(/\\s+/).filter(Boolean);
				}}
				hasClass(cls) {{
					return this.classes.includes(cls);
				}}
				matches(selector) {{
					if (!selector) return true;
					if (selector.startsWith("#")) return this.attrs.id === selector.slice(1);
					if (selector.startsWith(".")) {{
						const parts = selector.slice(1).split(".");
						return parts.every((c) => this.hasClass(c));
					}}
					return this.tag === selector.toLowerCase();
				}}
				append(child) {{
					child.parent = this;
					this.children.push(child);
				}}
				remove() {{
					if (!this.parent) return;
					this.parent.children = this.parent.children.filter((c) => c !== this);
					this.parent = null;
				}}
			}}

			function parseHtml(html) {{
				const nodes = [];
				const stack = [];
				const tokenRe = /<\\/?([a-zA-Z0-9-]+)([^>]*)>|([^<]+)/g;
				let match;
				while ((match = tokenRe.exec(html)) !== null) {{
					const [full, tag, attrStr, text] = match;
					if (text !== undefined) {{
						if (stack.length && text) {{
							stack[stack.length - 1].textContent += text;
						}}
						continue;
					}}
					if (full.startsWith("</")) {{
						stack.pop();
						continue;
					}}
					const attrs = {{}};
					const attrRe = /([a-zA-Z0-9_-]+)\\s*=\\s*"([^"]*)"/g;
					let am;
					while ((am = attrRe.exec(attrStr || "")) !== null) {{
						attrs[am[1]] = am[2];
					}}
					const el = new El(tag, attrs);
					if (stack.length) {{
						stack[stack.length - 1].append(el);
					}} else {{
						nodes.push(el);
					}}
					if (!full.endsWith("/>")) {{
						stack.push(el);
					}}
				}}
				return nodes;
			}}

			const headEl = new El("head");
			const eventRegistry = {{}};

			function wrap(els) {{
				const list = Array.isArray(els) ? els.filter(Boolean) : els ? [els] : [];
				const jq = {{
					_els: list,
					length: list.length,
					append(content) {{
						const parsed = typeof content === "string" ? parseHtml(content) : (content._els || [content]);
						for (const parent of list) {{
							for (const n of parsed) parent.append(n);
						}}
						return jq;
					}},
					html(content) {{
						if (content === undefined) return list[0] ? list[0].rawHtml : "";
						for (const parent of list) {{
							parent.children = [];
							parent.textContent = "";
							parent.rawHtml = content;
							for (const n of parseHtml(content)) parent.append(n);
						}}
						return jq;
					}},
					children(selector) {{
						const out = [];
						for (const el of list) {{
							for (const ch of el.children) {{
								if (!selector || ch.matches(selector)) out.push(ch);
							}}
						}}
						return wrap(out);
					}},
					find(selector) {{
						const out = [];
						function walk(el) {{
							for (const ch of el.children) {{
								if (ch.matches(selector)) out.push(ch);
								walk(ch);
							}}
						}}
						for (const el of list) walk(el);
						return wrap(out);
					}},
					last() {{
						return wrap(list.length ? [list[list.length - 1]] : []);
					}},
					attr(name, val) {{
						if (val === undefined) return list[0] ? list[0].attrs[name] : undefined;
						for (const el of list) el.attrs[name] = val;
						return jq;
					}},
					remove() {{
						for (const el of list) el.remove();
						return jq;
					}},
					each(fn) {{
						list.forEach((el, idx) => fn.call(el, idx, el));
						return jq;
					}},
					on(ev, fn) {{
						eventRegistry[ev] = eventRegistry[ev] || [];
						eventRegistry[ev].push(fn);
						return jq;
					}},
					off(ev) {{
						delete eventRegistry[ev];
						return jq;
					}},
					trigger(ev) {{
						for (const key of Object.keys(eventRegistry)) {{
							if (key === ev || key.startsWith(ev + ".")) {{
								for (const fn of eventRegistry[key]) fn();
							}}
						}}
						return jq;
					}},
				}};
				return jq;
			}}

			const docSentinel = {{ __isDoc: true }};
			function $(sel) {{
				if (!sel) return wrap([]);
				if (sel === docSentinel) return wrap([docSentinel]);
				if (sel === "head") return wrap([headEl]);
				if (typeof sel === "string" && sel.startsWith("#")) {{
					const id = sel.slice(1);
					const found = headEl.children.filter((c) => c.attrs.id === id);
					return wrap(found);
				}}
				if (sel instanceof El) return wrap([sel]);
				if (sel._els) return sel;
				return wrap([]);
			}}

			const escape_html = (s) =>
				String(s ?? "")
					.replace(/&/g, "&amp;")
					.replace(/</g, "&lt;")
					.replace(/>/g, "&gt;")
					.replace(/"/g, "&quot;")
					.replace(/'/g, "&#39;");

			const sandbox = {{
				console,
				setTimeout,
				clearTimeout,
				document: docSentinel,
				$,
				frappe: {{
					provide(ns) {{
						const parts = ns.split(".");
						let cur = sandbox;
						for (const p of parts) {{
							cur[p] = cur[p] || {{}};
							cur = cur[p];
						}}
					}},
					utils: {{ escape_html }},
					get_route_str: () => "point-of-sale",
				}},
				erpnext: {{
					PointOfSale: {{
						ItemSelector: class ItemSelector {{
							get_item_html(item) {{
								return `<div class="item-wrapper">${{escape_html(item.item_name)}}</div>`;
							}}
						}},
						ItemCart: class ItemCart {{
							constructor(frm) {{
								this.events = {{ get_frm: () => frm }};
								this.$cart_items_wrapper = wrap([new El("div", {{ class: "cart-items-section" }})]);
								this.get_cart_item_calls = 0;
							}}
							get_cart_item(item) {{
								this.get_cart_item_calls += 1;
								const matches = this.$cart_items_wrapper
									.children(".cart-item-wrapper")
									._els.filter((el) => el.attrs["data-row-name"] === item.name);
								return wrap(matches);
							}}
							render_cart_item(item_data, $item_to_update) {{
								if (!$item_to_update.length) {{
									this.$cart_items_wrapper.append(
										`<div class="cart-item-wrapper" data-row-name="${{escape_html(item_data.name)}}"></div><div class="seperator"></div>`
									);
									$item_to_update = this.get_cart_item(item_data);
								}}
								const descHtml = item_data.description
									? `<div class="item-desc">${{escape_html(item_data.description)}}</div>`
									: "";
								$item_to_update.html(
									`<div class="item-image item-abbr">TI</div>` +
									`<div class="item-name-desc">` +
										`<div class="item-name">${{escape_html(item_data.item_name)}}</div>` +
										descHtml +
									`</div>` +
									`<div class="item-qty-rate"><div class="item-qty">${{item_data.qty}} Nos</div></div>`
								);
							}}
						}},
					}},
				}},
			}};
			sandbox.window = sandbox;

			// Create a pre-existing cart with 1 row to verify retro-apply on load
			const preFrm = {{
				doc: {{
					items: [
						{{
							name: "row-pre-1",
							item_code: "PRE-SKU-001",
							item_name: "Pre Existing Item",
							description: "Old Description Should Disappear",
							qty: 1,
						}},
					],
				}},
			}};
			const preCart = new sandbox.erpnext.PointOfSale.ItemCart(preFrm);
			preCart.render_cart_item(preFrm.doc.items[0], wrap([]));
			sandbox.cur_pos = {{ cart: preCart }};

			const origSelectorFn = sandbox.erpnext.PointOfSale.ItemSelector.prototype.get_item_html;

			// Execute pos_cart_item_code.js
			const code = fs.readFileSync({js_path!r}, "utf8");
			vm.runInNewContext(code, sandbox, {{ filename: "pos_cart_item_code.js" }});

			// 1. ItemSelector must remain completely untouched
			assert.strictEqual(
				sandbox.erpnext.PointOfSale.ItemSelector.prototype.get_item_html,
				origSelectorFn,
				"ItemSelector.prototype.get_item_html must not be modified"
			);

			// 2. Retro-apply must have replaced description on pre-existing cart row
			const preRow = preCart.$cart_items_wrapper.children(".cart-item-wrapper")._els[0];
			const preDescNodes = wrap([preRow]).children(".item-name-desc").children(".item-desc")._els;
			assert.strictEqual(preDescNodes.length, 1);
			assert.strictEqual(preDescNodes[0].hasClass("jk-cart-item-code"), true);
			assert.strictEqual(wrap([preDescNodes[0]]).children(".jk-item-code-pill")._els[0].textContent, "PRE-SKU-001");

			// 3. Test new cart scenarios: with desc, without desc, XSS chars, empty item_code, update row
			const frm = {{ doc: {{ items: [] }} }};
			const cart = new sandbox.erpnext.PointOfSale.ItemCart(frm);
			sandbox.cur_pos = {{ cart }};

			const cases = [
				{{ name: "r1", item_code: "CAM-BLK-001", item_name: "Canon 200D", description: "Should NOT show", qty: 1 }},
				{{ name: "r2", item_code: "ITM-NO-DESC", item_name: "No Desc Item", description: "", qty: 2 }},
				{{ name: "r3", item_code: '<img src=x>&"A\\'B', item_name: "Special", description: "desc", qty: 1 }},
				{{ name: "r4", item_code: "", item_name: "Blank Code", description: "Should be removed", qty: 1 }},
			];

			for (const row of cases) {{
				frm.doc.items.push(row);
				cart.render_cart_item(row, wrap([]));
			}}

			const rows = cart.$cart_items_wrapper.children(".cart-item-wrapper")._els;
			assert.strictEqual(rows.length, 4);

			// r1: description replaced by CAM-BLK-001
			const r1Desc = wrap([rows[0]]).children(".item-name-desc").children(".item-desc")._els;
			assert.strictEqual(r1Desc.length, 1);
			assert.strictEqual(r1Desc[0].attrs.title, "CAM-BLK-001");
			assert.strictEqual(wrap([r1Desc[0]]).children(".jk-item-code-pill")._els[0].textContent, "CAM-BLK-001");

			// r2: no description -> item_code still rendered
			const r2Desc = wrap([rows[1]]).children(".item-name-desc").children(".item-desc")._els;
			assert.strictEqual(r2Desc.length, 1);
			assert.strictEqual(wrap([r2Desc[0]]).children(".jk-item-code-pill")._els[0].textContent, "ITM-NO-DESC");

			// r3: special chars HTML-escaped (no unescaped <img child created!)
			const r3Desc = wrap([rows[2]]).children(".item-name-desc").children(".item-desc")._els;
			assert.strictEqual(r3Desc.length, 1);
			assert.strictEqual(wrap([r3Desc[0]]).find("img").length, 0);
			assert.strictEqual(
				wrap([r3Desc[0]]).children(".jk-item-code-pill")._els[0].textContent,
				"&lt;img src=x&gt;&amp;&quot;A&#39;B"
			);

			// r4: blank item_code -> description removed, no empty pill rendered
			const r4Desc = wrap([rows[3]]).children(".item-name-desc").children(".item-desc")._els;
			assert.strictEqual(r4Desc.length, 0);

			// Update existing row r1 (qty 1 -> 5): must not duplicate pill
			cases[0].qty = 5;
			cart.render_cart_item(cases[0], wrap([rows[0]]));
			const r1DescAfter = wrap([rows[0]]).children(".item-name-desc").children(".item-desc")._els;
			assert.strictEqual(r1DescAfter.length, 1);
			assert.strictEqual(wrap([r1DescAfter[0]]).children(".jk-item-code-pill")._els[0].textContent, "CAM-BLK-001");

			// 4. Route re-entry idempotency: no double patch, single <style> tag
			const patchedRenderFn = sandbox.erpnext.PointOfSale.ItemCart.prototype.render_cart_item;
			$(docSentinel).trigger("page-change");
			$(docSentinel).trigger("page-change");
			assert.strictEqual(sandbox.erpnext.PointOfSale.ItemCart.prototype.render_cart_item, patchedRenderFn);
			assert.strictEqual(headEl.children.filter((c) => c.attrs.id === "jk-pos-cart-item-code-style").length, 1);

			// 5. Stress test: 200 items added + 50 updates + full 200-item re-render
			const bigFrm = {{ doc: {{ items: [] }} }};
			const bigCart = new sandbox.erpnext.PointOfSale.ItemCart(bigFrm);
			const t0 = Date.now();
			for (let i = 0; i < 200; i++) {{
				const item = {{
					name: "big-row-" + i,
					item_code: "SKU-" + String(i + 1).padStart(4, "0"),
					item_name: "Bulk Item " + i,
					description: "Verbose description text for item " + i,
					qty: 1,
				}};
				bigFrm.doc.items.push(item);
				bigCart.render_cart_item(item, wrap([]));
			}}
			// Verify fast O(1) resolution: our wrapper did NOT add extra get_cart_item calls beyond ERPNext's 1 per insert
			assert.strictEqual(bigCart.get_cart_item_calls, 200);

			const bigRows = bigCart.$cart_items_wrapper.children(".cart-item-wrapper")._els;
			assert.strictEqual(bigRows.length, 200);
			for (let i = 0; i < 50; i++) {{
				bigFrm.doc.items[i].qty = 3;
				bigCart.render_cart_item(bigFrm.doc.items[i], wrap([bigRows[i]]));
			}}
			// No extra get_cart_item calls on updates either
			assert.strictEqual(bigCart.get_cart_item_calls, 200);

			const elapsedMs = Date.now() - t0;
			assert.ok(elapsedMs < 2000, "200-item stress test took too long: " + elapsedMs + "ms");

			for (let i = 0; i < 200; i++) {{
				const descNodes = wrap([bigRows[i]]).children(".item-name-desc").children(".item-desc")._els;
				assert.strictEqual(descNodes.length, 1);
				assert.strictEqual(
					wrap([descNodes[0]]).children(".jk-item-code-pill")._els[0].textContent,
					"SKU-" + String(i + 1).padStart(4, "0")
				);
			}}
			console.log("ALL_POS_CART_ITEM_CODE_JS_CHECKS_PASSED", {{ elapsedMs }});
			"""
		)

		run_proc = subprocess.run(
			[node_bin, "-e", harness],
			capture_output=True,
			text=True,
			check=False,
		)
		self.assertEqual(
			run_proc.returncode,
			0,
			f"JS behavioral test failed:\nSTDOUT:\n{run_proc.stdout}\nSTDERR:\n{run_proc.stderr}",
		)
		self.assertIn("ALL_POS_CART_ITEM_CODE_JS_CHECKS_PASSED", run_proc.stdout)
