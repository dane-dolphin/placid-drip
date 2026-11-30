"""Student invites, and the enrolment they turn into.

An invite is a standing offer of a place in one or more batches, keyed on an
email address and carrying a secret key that makes its link usable.

Self-registration is disabled on this site, so the invite link is the one way a
new student can get an account: `/invite?key=...` shows a registration form and
`register` creates the account, because holding a valid key is authorisation
enough. The student then chooses which of the invited batches to join, in
`accept`. Someone who already has an account never sees any of that -
`send_invites` enrols them on the spot, since there is nothing to wait for.

The `User.after_insert` hook still applies pending invites to accounts created
any other way - an admin adding the person in Desk, a social login. It matches
on email rather than on the key, so that path needs nothing from the invitee.

Creating the `LMS Batch Enrollment` row is all that is needed to enrol someone in
the batch's courses too: `LMSBatchEnrollment.after_insert` already calls
`enroll_member_in_batch_courses`.
"""

import re

import frappe
from frappe import _
from frappe.utils import get_url, now_datetime, validate_email_address

from placid_drip.facilitator import get_facilitated_batch_names, is_staff
from placid_drip.student_accounts import create_student_account, user_for_email  # noqa: F401 - re-exported

#: Anything a human might paste between addresses: commas, semicolons, newlines,
#: tabs or plain spaces. Pasting a column out of a spreadsheet has to just work.
SPLIT_PATTERN = re.compile(r"[,;\s]+")

#: `Anna Smith <anna@example.com>` - the shape you get pasting out of a mail client.
#: The display name is consumed along with the brackets, not just stripped off the
#: address, so it never reaches the splitter and gets reported as a bad address.
ANGLE_PATTERN = re.compile(r'(?:"[^"]*"\s*|[^,;<>]*)<([^<>@\s]+@[^<>@\s]+)>')

def parse_emails(raw) -> tuple[list[str], list[str]]:
	"""Split a pasted blob into (valid, invalid) address lists.

	Order is preserved and duplicates are dropped, so the facilitator gets a
	result list they can actually reconcile against what they pasted.
	"""
	text = " ".join(str(i or "") for i in raw) if isinstance(raw, (list, tuple)) else str(raw or "")

	# Pull "Anna Smith <anna@example.com>" down to the address first. Splitting on
	# whitespace without this would turn the display name into two entries and
	# report them back as invalid addresses, which reads as a failure when the
	# paste was in fact perfectly good.
	text = ANGLE_PATTERN.sub(lambda m: f" {m.group(1)} ", text)

	candidates = SPLIT_PATTERN.split(text)

	valid, invalid, seen = [], [], set()

	for candidate in candidates:
		email = candidate.strip().strip("<>").lower()
		if not email:
			continue
		if email in seen:
			continue
		seen.add(email)

		if validate_email_address(email):
			valid.append(email)
		else:
			invalid.append(email)

	return valid, invalid


def get_invitable_batches(user: str) -> list[str] | None:
	"""Batches `user` may invite into. `None` means "no restriction"."""
	if is_staff(user):
		return None

	return get_facilitated_batch_names(user)


def assert_can_invite(batches: list[str], user: str) -> None:
	"""A facilitator may only invite into batches they evaluate or instruct.

	Without this, the Batch Evaluator write permission on Student Invite would let
	any facilitator enrol students into any batch on the site - a wider grant than
	the feature is asking for.
	"""
	allowed = get_invitable_batches(user)
	if allowed is None:
		return

	forbidden = [b for b in batches if b not in set(allowed)]
	if forbidden:
		frappe.throw(
			_("You can only invite students to batches you evaluate or instruct: {0}").format(
				", ".join(forbidden)
			),
			frappe.PermissionError,
		)


def enroll_in_batches(member: str, batches: list[str]) -> list[str]:
	"""Enrol `member` into each batch. Returns the batches newly enrolled into.

	`ignore_permissions` because every caller has already been authorised more
	strictly than the doctype-level check would manage: the facilitator by
	`assert_can_invite`, which is bounded to their own batches, and the student by
	holding the invite's key for their own address.
	"""
	added = []

	for batch in batches:
		if not batch:
			continue

		if frappe.db.exists("LMS Batch Enrollment", {"batch": batch, "member": member}):
			continue

		try:
			enrollment = frappe.new_doc("LMS Batch Enrollment")
			enrollment.batch = batch
			enrollment.member = member
			# after_insert on this doctype enrolls the member into the batch's
			# courses, which is the whole point of routing through it rather than
			# writing the row directly.
			enrollment.insert(ignore_permissions=True)
			added.append(batch)
		except Exception:
			# One failing batch must not strand the others, but it must not vanish
			# either - a silently half-applied invite is worse than a loud one.
			frappe.log_error(
				title="Student invite enrollment failed",
				message=f"batch={batch} member={member}\n\n{frappe.get_traceback()}",
			)

	return added


def _existing_pending_invite(email: str):
	name = frappe.db.exists("Student Invite", {"email": email, "status": "Pending"})
	return frappe.get_doc("Student Invite", name) if name else None


def create_or_update_invite(email: str, batches: list[str]):
	"""One pending invite per address, accumulating batches on re-invite.

	Re-inviting somebody who is already pending adds the new batches to the
	existing invite instead of creating a second one, so a second invite cannot
	quietly supersede the batches named by the first - and the link already in
	their inbox keeps working, now for both batches.
	"""
	invite = _existing_pending_invite(email)

	if invite:
		known = set(invite.batch_names())
		for batch in batches:
			if batch not in known:
				invite.append("batches", {"batch": batch})
		invite.save(ignore_permissions=True)
		return invite, False

	invite = frappe.new_doc("Student Invite")
	invite.email = email
	for batch in batches:
		invite.append("batches", {"batch": batch})
	invite.insert(ignore_permissions=True)

	return invite, True


def send_invite_email(invite) -> bool:
	"""Best-effort delivery. Returns whether it was handed to the mail queue.

	Never raises: a mail failure must not roll back the invite, because the UI
	offers the link for copying and the invite is perfectly usable without the
	email ever arriving.
	"""
	try:
		frappe.sendmail(
			recipients=[invite.email],
			subject=_("You have been invited to join {0}").format(_site_name()),
			message=_invite_email_body(invite, batch_titles(invite)),
			reference_doctype=invite.doctype,
			reference_name=invite.name,
			retry=3,
		)
		return True
	except Exception:
		frappe.log_error(
			title="Student invite email failed",
			message=f"invite={invite.name} email={invite.email}\n\n{frappe.get_traceback()}",
		)
		return False


def _site_name() -> str:
	return frappe.db.get_single_value("Website Settings", "app_name") or "Placid Academy"


def _invite_email_body(invite, titles: list[str]) -> str:
	items = "".join(f"<li>{frappe.utils.escape_html(t)}</li>" for t in titles)

	return f"""
		<p>{_("You have been invited to join the following on {0}:").format(frappe.utils.escape_html(_site_name()))}</p>
		<ul>{items}</ul>
		<p>
			<a href="{invite.invite_url}">{_("Accept your invitation")}</a>
		</p>
		<p style="color:#666;font-size:13px">
			{_("This link is for {0}. It lets you create your account and join the batch.").format(frappe.utils.escape_html(invite.email))}
		</p>
	"""


def landing_path_for(batches: list[str]) -> str:
	"""Where someone who has just accepted an invite should go.

	One batch: its first course, ready to start - the same page a join link opens.
	Several: the list of their batches, since no single course is the obvious one.
	"""
	from placid_drip import batch_links

	batches = [b for b in batches if b]
	if len(batches) == 1:
		return batch_links.landing_path(batches[0])
	return "/lms/batches"


def batch_titles(invite) -> list[str]:
	return [frappe.db.get_value("LMS Batch", row.batch, "title") or row.batch for row in invite.batches]


def send_invites(emails, batches: list[str]) -> dict:
	"""Invite each address to each batch. See `api.student_invites.send_invites`."""
	user = frappe.session.user
	batches = [b for b in dict.fromkeys(batches or []) if b]

	if not batches:
		frappe.throw(_("Select at least one batch."))

	missing = [b for b in batches if not frappe.db.exists("LMS Batch", b)]
	if missing:
		frappe.throw(_("Unknown batch: {0}").format(", ".join(missing)))

	assert_can_invite(batches, user)

	valid, invalid = parse_emails(emails)
	if not valid:
		frappe.throw(_("No valid email addresses found."))

	result = {
		"invited": [],
		"enrolled": [],
		"already_enrolled": [],
		"invalid": invalid,
		"email_failed": [],
	}

	for email in valid:
		existing_user = user_for_email(email)

		if existing_user:
			# They already have an account, so there is nothing to wait for - enrol
			# them now rather than sending a registration link they do not need.
			added = enroll_in_batches(existing_user, batches)
			(result["enrolled"] if added else result["already_enrolled"]).append(email)
			continue

		invite, _created = create_or_update_invite(email, batches)
		result["invited"].append(email)

		if not send_invite_email(invite):
			result["email_failed"].append(email)

	return result


def is_invitee(invite, user: str) -> bool:
	"""Is the signed-in `user` the person this invite was addressed to?

	Compared on the User's email rather than its id: they usually match, but an
	address edited after the account was created leaves the id on the old one.
	"""
	if not user or user == "Guest":
		return False

	user_email = (frappe.db.get_value("User", user, "email") or user).strip().lower()
	return user_email == (invite.email or "").strip().lower()


def get_invite_by_key(key: str):
	"""The invite behind a link, whatever its status. None for an unknown key."""
	key = (key or "").strip()
	if not key:
		return None

	name = frappe.db.exists("Student Invite", {"invite_key": key})
	return frappe.get_doc("Student Invite", name) if name else None


def register(key: str, first_name: str, last_name: str, password: str):
	"""Create the account an invite link was sent for, and return the User.

	Self-registration is disabled on this site (`Website Settings.disable_signup`),
	so this does not go through `sign_up`; the invite key is the authorisation.
	The account is bound to the invited address - the form shows it read-only - so
	a link forwarded to somebody else cannot register a different person.

	The invite is deliberately *not* applied here. The `User.after_insert` hook
	would normally do that, and is told to stand down with `skip_pending_invites`,
	so the student gets to pick which of the invited batches to join on the next
	screen rather than being enrolled in all of them behind their back.
	"""
	invite = get_invite_by_key(key)
	if not invite or invite.status != "Pending":
		frappe.throw(
			_("This invite link is not valid, or has already been used."),
			frappe.DoesNotExistError,
		)

	if user_for_email(invite.email):
		frappe.throw(_("An account already exists for {0}. Please log in to accept the invite.").format(invite.email))

	return create_student_account(
		invite.email, first_name, last_name, password, skip_pending_invites=True
	)


def accept(invite, user: str, batches: list[str] | None = None) -> list[str]:
	"""Enrol `user` in the chosen batches and close the invite. Returns them.

	`batches` is the student's selection; `None` means every batch on the invite,
	which is what the `User.after_insert` hook wants. Batches that were offered but
	not chosen are removed from the invite rather than left behind, so the record
	- and the facilitator's Students page, which lists invite batches - reflects
	what the person actually joined.
	"""
	offered = invite.batch_names()

	if batches is None:
		chosen = offered
	else:
		chosen = [b for b in dict.fromkeys(batches) if b]
		unknown = [b for b in chosen if b not in offered]
		if unknown:
			frappe.throw(_("You were not invited to: {0}").format(", ".join(unknown)))
		if not chosen:
			frappe.throw(_("Choose at least one batch to join."))

	enroll_in_batches(user, chosen)

	invite.batches = [row for row in invite.batches if row.batch in chosen]
	invite.status = "Accepted"
	invite.accepted_user = user
	invite.accepted_on = now_datetime()
	invite.save(ignore_permissions=True)

	return chosen


def accept_for_user(doc, method=None) -> None:
	"""`User.after_insert` hook: apply any pending invite for this address.

	Runs for every new User on the site, so it exits immediately when there is no
	pending invite - which is the overwhelmingly common case. `register` sets
	`skip_pending_invites` so the student chooses their batches on the invite page
	instead; every other way of creating the account gets all of them.
	"""
	if doc.flags.skip_pending_invites:
		return

	email = (doc.email or doc.name or "").strip().lower()
	if not email:
		return

	# This hook is registered against User, so it also fires while the app is being
	# installed or migrated - potentially before Student Invite has been synced.
	# Querying a table that does not exist yet would abort the install.
	if frappe.flags.in_install or frappe.flags.in_migrate:
		return

	if not frappe.db.table_exists("Student Invite"):
		return

	pending = frappe.get_all(
		"Student Invite",
		filters={"email": email, "status": "Pending"},
		pluck="name",
	)

	for name in pending:
		accept(frappe.get_doc("Student Invite", name), doc.name)


def get_invite_url(key: str) -> str:
	return f"{get_url()}/invite?key={key}"


def resend_account_setup(user: str) -> bool:
	"""Re-send a password-setup link for an account that exists but was never used.

	Accounts provisioned by the earlier invite flow got a welcome email and nothing
	else, so someone who lost it has no way in. Returns whether it was queued, so
	the UI can fall back to telling the facilitator to chase it.
	"""
	try:
		frappe.get_doc("User", user).reset_password(send_email=True)
		return True
	except Exception:
		frappe.log_error(
			title="Student invite password email failed",
			message=f"user={user}\n\n{frappe.get_traceback()}",
		)
		return False
