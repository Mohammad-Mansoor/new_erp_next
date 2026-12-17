/* global frappe, __ */
/**
 * Permission-gated expandable "Dashboards" link in the Frappe Desk left sidebar.
 *
 * Driven strictly by server-computed ``frappe.boot.ceo_command_center``:
 * - Unauthorized users (missing Page Role OR 0 assigned tabs in CEO Dashboard Access)
 *   NEVER see the sidebar link or any sub-items.
 * - Authorized users see "Dashboards" with collapsible child links strictly limited
 *   to their permitted tabs, routing directly to ``/app/ceo-command-center/<tab_key>``.
 */
(function () {
	const STORAGE_KEY = "jk_dashboards_sidebar_expanded";
	const ITEM_CLASS = "jk-dashboards-sidebar-item";

	function get_cfg() {
		return (window.frappe && frappe.boot && frappe.boot.ceo_command_center) || null;
	}

	function is_expanded() {
		try {
			const raw = window.localStorage.getItem(STORAGE_KEY);
			if (raw === null) return true;
			return raw === "1";
		} catch (e) {
			return true;
		}
	}

	function set_expanded(val) {
		try {
			window.localStorage.setItem(STORAGE_KEY, val ? "1" : "0");
		} catch (e) {
			// ignore private browsing storage errors
		}
	}

	function hide_unauthorized_workspace_links() {
		const cfg = get_cfg();
		if (cfg && cfg.can_access) return;
		// If a user has Layer 1 Page Role but 0 Layer 2 tabs in CEO Dashboard Access,
		// hide any card link pointing to ceo-command-center inside Workspace pages.
		$('a[href="/app/ceo-command-center"], a[href^="/app/ceo-command-center/"]')
			.closest(".link-item, .shortcut-widget-box")
			.hide();
	}

	function build_sidebar_node(cfg) {
		const tabs = cfg.allowed_tabs || [];
		const expanded = is_expanded();
		const chevron = expanded ? "es-line-up" : "es-line-down";

		const $container = $(`
			<div class="sidebar-item-container ${ITEM_CLASS}" data-jk-dashboards-nav="1">
				<div class="desk-sidebar-item standard-sidebar-item">
					<a href="/app/ceo-command-center" class="item-anchor" title="${__("Dashboards")}">
						<span class="sidebar-item-icon" item-icon="chart">
							${frappe.utils.icon("chart", "md")}
						</span>
						<span class="sidebar-item-label">${__("Dashboards")}</span>
					</a>
					<div class="sidebar-item-control">
						<button type="button" class="btn-reset drop-icon jk-dashboards-toggle" aria-label="${__("Toggle Dashboards")}">
							${frappe.utils.icon(chevron, "sm")}
						</button>
					</div>
				</div>
				<div class="sidebar-child-item nested-container ${expanded ? "" : "hidden"}"></div>
			</div>
		`);

		const $children = $container.find(".sidebar-child-item");
		tabs.forEach((tab) => {
			const iconName = tab.icon || "chart";
			const label = __(tab.short_label || tab.label || tab.key);
			const $child = $(`
				<div class="sidebar-item-container">
					<div class="desk-sidebar-item standard-sidebar-item">
						<a
							href="/app/ceo-command-center/${encodeURIComponent(tab.key)}"
							class="item-anchor jk-dashboard-tab-anchor"
							data-jk-tab="${frappe.utils.escape_html(tab.key)}"
							title="${frappe.utils.escape_html(__(tab.label || label))}"
						>
							<span class="sidebar-item-icon" item-icon="${frappe.utils.escape_html(iconName)}">
								${frappe.utils.icon(iconName, "sm")}
							</span>
							<span class="sidebar-item-label">${frappe.utils.escape_html(label)}</span>
						</a>
					</div>
				</div>
			`);
			$children.append($child);
		});

		// Parent click: route directly to first authorized tab
		$container.find("> .desk-sidebar-item > a.item-anchor").on("click", (e) => {
			e.preventDefault();
			close_mobile_sidebar();
			frappe.route_options = { tab: cfg.default_tab || "" };
			frappe.set_route("ceo-command-center");
		});

		// Chevron toggle: expand / collapse authorized sub-items cleanly
		$container.find(".jk-dashboards-toggle").on("click", (e) => {
			e.preventDefault();
			e.stopPropagation();
			const nowHidden = $children.hasClass("hidden");
			$children.toggleClass("hidden", !nowHidden);
			set_expanded(nowHidden);
			const nextIcon = nowHidden ? "#es-line-up" : "#es-line-down";
			$(e.currentTarget).find("use").attr("href", nextIcon);
		});

		// Child click: deep-link directly to that authorized dashboard tab
		$container.on("click", ".jk-dashboard-tab-anchor", (e) => {
			e.preventDefault();
			const tabKey = $(e.currentTarget).attr("data-jk-tab");
			if (!tabKey) return;
			close_mobile_sidebar();
			frappe.route_options = { tab: tabKey };
			frappe.set_route("ceo-command-center", tabKey);
		});

		return $container;
	}

	function close_mobile_sidebar() {
		$(".list-sidebar.hidden-xs.hidden-sm").removeClass("opened");
		$(".close-sidebar").css("display", "none");
		$("body").css("overflow", "auto");
	}

	function inject_into_workspace_sidebar(workspaceInst) {
		const cfg = get_cfg();
		if (!workspaceInst || !workspaceInst.sidebar) return;

		workspaceInst.sidebar.find(`.${ITEM_CLASS}`).remove();

		if (!cfg || !cfg.can_access || !(cfg.allowed_tabs || []).length) {
			return;
		}

		const $publicSection = workspaceInst.sidebar.find(
			'.standard-sidebar-section[data-title="Public"]'
		);
		const $targetSection = $publicSection.length
			? $publicSection
			: workspaceInst.sidebar.find(".standard-sidebar-section").first();

		if (!$targetSection.length) return;

		// Ensure section is visible even if user has few/no other public workspaces
		$targetSection.removeClass("hidden");

		const $node = build_sidebar_node(cfg);
		const $headerBtn = $targetSection.find("> .standard-sidebar-label").first();
		if ($headerBtn.length) {
			$node.insertAfter($headerBtn);
		} else {
			$targetSection.prepend($node);
		}
	}

	function install_hook() {
		if (!window.frappe || !frappe.views || !frappe.views.Workspace) return false;
		const proto = frappe.views.Workspace.prototype;
		if (!proto || proto.__jk_dashboards_sidebar_patched) return true;

		const origMakeSidebar = proto.make_sidebar;
		proto.make_sidebar = function (...args) {
			const ret = origMakeSidebar.apply(this, args);
			try {
				inject_into_workspace_sidebar(this);
			} catch (err) {
				console.error("Failed to render Dashboards sidebar link:", err);
			}
			return ret;
		};
		proto.__jk_dashboards_sidebar_patched = true;

		// If the workspace already rendered before this hook attached, inject now
		if (frappe.workspace && frappe.workspace.sidebar) {
			inject_into_workspace_sidebar(frappe.workspace);
		}
		return true;
	}

	$(document).ready(() => {
		if (!install_hook()) {
			// Wait briefly for lazy Desk bundle initialization if needed
			let attempts = 0;
			const timer = setInterval(() => {
				attempts += 1;
				if (install_hook() || attempts >= 25) {
					clearInterval(timer);
				}
			}, 150);
		}

		// Cleanly hide workspace card link for Layer-1-only (0-tab) users on route changes
		if (frappe.router && frappe.router.on) {
			frappe.router.on("change", () => {
				setTimeout(hide_unauthorized_workspace_links, 150);
			});
		}
	});
})();
