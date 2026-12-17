import frappe
from frappe.utils import cint


def _get_sync_node_context() -> tuple[bool, str]:
	"""Return ``(is_cloud, branch_id)`` from ``Branch Sync Config`` if available.

	Falls back to ``(True, "")`` when ``jk_sync`` is not installed or ``User.branch_id``
	does not exist so ``jahan_kodak`` remains decoupled from ``jk_sync``.
	"""
	if not frappe.db.exists("DocType", "Branch Sync Config"):
		return True, ""
	if not frappe.db.has_column("User", "branch_id"):
		return True, ""

	is_cloud = cint(frappe.db.get_single_value("Branch Sync Config", "is_cloud")) == 1
	branch_id = (frappe.db.get_single_value("Branch Sync Config", "branch_id") or "").strip()
	return is_cloud, branch_id


def _format_cashier_label(user: dict, *, show_branch: bool = False) -> str:
	name = (user.get("name") or "").strip()
	full_name = (user.get("full_name") or "").strip()
	branch_id = (user.get("branch_id") or "").strip()

	if full_name and full_name.lower() != name.lower():
		label = f"{full_name} ({name})"
	else:
		label = name

	if show_branch and branch_id:
		label = f"{label} — {branch_id}"

	return label


def _get_allowed_cashiers(is_cloud: bool, branch_id: str, current_user: str) -> list[dict]:
	"""Return formatted cashier options according to Cloud vs Local Branch rules.

	- Cloud (``is_cloud=True``): all enabled System Users (admin and non-admin, with or
	  without ``branch_id``), excluding ``Guest``.
	- Local Branch (``is_cloud=False``): only enabled System Users matching the branch's
	  ``branch_id``. Always ensures ``current_user`` is present so the default selection
	  matches the logged-in POS user even if an admin without ``branch_id`` logs in.
	"""
	has_branch_col = frappe.db.has_column("User", "branch_id")
	user_fields = ["name", "full_name"] + (["branch_id"] if has_branch_col else [])

	base_filters: dict = {
		"enabled": 1,
		"user_type": "System User",
		"name": ["!=", "Guest"],
	}

	effective_branch_id = (branch_id or "").strip()
	if not is_cloud and not effective_branch_id and has_branch_col and current_user and current_user != "Guest":
		effective_branch_id = (frappe.db.get_value("User", current_user, "branch_id") or "").strip()

	if is_cloud:
		users = frappe.get_all(
			"User",
			filters=base_filters,
			fields=user_fields,
			ignore_permissions=True,
		)
	elif effective_branch_id and has_branch_col:
		branch_filters = {**base_filters, "branch_id": effective_branch_id}
		users = frappe.get_all(
			"User",
			filters=branch_filters,
			fields=user_fields,
			ignore_permissions=True,
		)
	else:
		users = []

	existing_names = {u.get("name") for u in users}
	if current_user and current_user != "Guest" and current_user not in existing_names:
		current_doc = frappe.db.get_value("User", current_user, user_fields, as_dict=True)
		if current_doc:
			users.append(current_doc)

	users.sort(
		key=lambda u: (
			(u.get("full_name") or u.get("name") or "").lower(),
			(u.get("name") or "").lower(),
		)
	)

	return [
		{
			"value": u["name"],
			"label": _format_cashier_label(u, show_branch=is_cloud),
			"full_name": u.get("full_name") or u["name"],
			"branch_id": (u.get("branch_id") or "").strip() if has_branch_col else "",
		}
		for u in users
		if u.get("name")
	]


@frappe.whitelist()
def get_cashier_filter_options():
	"""Return cashier filter choices and default cashier for POS Recent Orders."""
	frappe.has_permission("POS Invoice", "read", throw=True)

	current_user = frappe.session.user
	is_cloud, branch_id = _get_sync_node_context()
	cashiers = _get_allowed_cashiers(is_cloud=is_cloud, branch_id=branch_id, current_user=current_user)

	return {
		"is_cloud": is_cloud,
		"branch_id": branch_id,
		"current_user": current_user,
		"cashiers": cashiers,
	}


@frappe.whitelist()
def get_past_order_list(search_term="", status="", limit=20, cashier=None):
	"""Override of ERPNext ``get_past_order_list`` adding branch-safe cashier (``owner``) filtering.

	Preserves backward compatibility with callers invoking ``(search_term, status, limit)``.
	"""
	fields = [
		"name",
		"grand_total",
		"currency",
		"customer",
		"customer_name",
		"posting_time",
		"posting_date",
		"owner",
	]

	status_clean = (status or "").strip()
	if not status_clean:
		return []

	search_term_clean = (search_term or "").strip()
	page_length = max(1, min(cint(limit) or 20, 200))

	filters: dict = {"status": status_clean}

	if cashier is not None:
		cashier_clean = (cashier or "").strip()
		is_cloud, branch_id = _get_sync_node_context()

		if is_cloud:
			if cashier_clean:
				filters["owner"] = cashier_clean
		else:
			allowed_usernames = {
				row["value"]
				for row in _get_allowed_cashiers(
					is_cloud=False,
					branch_id=branch_id,
					current_user=frappe.session.user,
				)
			}
			if cashier_clean:
				if cashier_clean not in allowed_usernames:
					return []
				filters["owner"] = cashier_clean
			elif allowed_usernames:
				filters["owner"] = ["in", sorted(allowed_usernames)]
			else:
				return []

	query_kwargs: dict = {
		"filters": filters,
		"fields": fields,
		"order_by": "modified desc",
		"page_length": page_length,
	}

	if search_term_clean:
		query_kwargs["or_filters"] = {
			"name": ["like", f"%{search_term_clean}%"],
			"customer_name": ["like", f"%{search_term_clean}%"],
			"customer": ["like", f"%{search_term_clean}%"],
		}

	return frappe.db.get_list("POS Invoice", **query_kwargs)
