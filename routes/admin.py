import re
import secrets
from datetime import datetime, timedelta

from flask import (
    Blueprint, render_template, redirect, url_for, request, flash, abort, current_app,
    send_from_directory,
)
from flask_login import login_required, current_user
from sqlalchemy import func
from werkzeug.datastructures import MultiDict

import storage
from extensions import db
from models import User, Meeting, MeetingInvite, MeetingRequest, MEETING_TYPES, SchoolClass
from models import MeetingParticipant, MeetingGuest, Recording
from models import DEFAULT_SESSION_MINUTES, MIN_SESSION_MINUTES, MAX_SESSION_MINUTES
from models import Announcement, ANNOUNCEMENT_AUDIENCES
from models import TeacherProfile, TeacherVerificationDocument, CAMBRIDGE_STAGES, STUDENT_PROGRAMS
from models import StudentProfile, StudentVerificationDocument, StudentTeacherAssignment, ParentStudentLink
from permissions import admin_required
from school import (
    active_classes, class_roster, find_conflict, resync_rosters, sync_lesson_roster,
)

admin_bp = Blueprint("admin", __name__)


# ---------------------------------------------------------------------------
# Sessions. The admin hosts consultations and ordinary meetings. Teaching is
# different: a timetabled lesson (one class + one teacher) or an ad-hoc session
# the admin sets up for a teacher and chosen people. In those the TEACHER is
# the host — they open the room and admit the guests — and the admin is not
# part of it. In every case: no invite, no entry.
# ---------------------------------------------------------------------------

def _parse_local_datetime(raw):
    try:
        return datetime.fromisoformat((raw or "").strip())
    except ValueError:
        return None


def _parse_minutes(raw):
    """Session length in minutes: blank -> the default, bad/out of range -> None."""
    raw = (raw or "").strip()
    if not raw:
        return DEFAULT_SESSION_MINUTES
    try:
        minutes = int(raw)
    except ValueError:
        return None
    return minutes if MIN_SESSION_MINUTES <= minutes <= MAX_SESSION_MINUTES else None


_LENGTH_ERROR = f"Session length must be between {MIN_SESSION_MINUTES} and {MAX_SESSION_MINUTES} minutes."


def _invitable_users(exclude_ids=()):
    return (
        User.query.filter(User.is_banned.is_(False), User.id != current_user.id)
        .filter(~User.id.in_(list(exclude_ids) or [0]))
        .order_by(User.name).all()
    )


def _approved_teachers():
    return (
        User.query.join(TeacherProfile, TeacherProfile.user_id == User.id)
        .filter(TeacherProfile.status == "approved", User.is_banned.is_(False))
        .order_by(User.name).all()
    )


def _conflict_message(found):
    other, who = found
    what = "That teacher is" if who == "teacher" else "That class is"
    return (f"{what} already booked at that time: \"{other.title}\" on "
            f"{other.scheduled_time:%a %d %b %H:%M} UTC. Pick another time.")


@admin_bp.route("/admin/meetings")
@login_required
@admin_required
def meetings():
    lesson = db.or_(Meeting.class_id.isnot(None),
                    db.and_(Meeting.meeting_type == "class", Meeting.series_id.isnot(None)))
    not_lesson = db.and_(Meeting.class_id.is_(None),
                         db.or_(Meeting.meeting_type != "class", Meeting.series_id.is_(None)))
    active = Meeting.query.filter(db.or_(Meeting.status == "live",
                                         db.and_(Meeting.status == "scheduled", not_lesson))).all()
    active.sort(key=lambda m: m.scheduled_time or m.created_at)
    past = (
        Meeting.query.filter(db.or_(Meeting.status == "ended",
                                    db.and_(Meeting.status == "cancelled", db.not_(lesson))))
        .order_by(Meeting.created_at.desc()).limit(30).all()
    )
    return render_template("admin/meetings.html", active=active, past=past)


def _render_new_meeting(form):
    return render_template("admin/new_meeting.html", users=_invitable_users(),
                           teachers=_approved_teachers(), classes=active_classes(),
                           types=MEETING_TYPES, form=form)


@admin_bp.route("/admin/meetings/new", methods=["GET", "POST"])
@login_required
@admin_required
def new_meeting():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        host_mode = "teacher" if request.form.get("host_mode") == "teacher" else "admin"
        meeting_type = request.form.get("meeting_type", "consultation")
        if meeting_type not in {k for k, _ in MEETING_TYPES}:
            meeting_type = "consultation"
        scheduled_time = _parse_local_datetime(request.form.get("scheduled_time"))
        minutes = _parse_minutes(request.form.get("duration_minutes"))
        description = request.form.get("description", "").strip()

        if not title or scheduled_time is None:
            flash("A title and a date/time are required.", "error")
            return _render_new_meeting(request.form)
        if minutes is None:
            flash(_LENGTH_ERROR, "error")
            return _render_new_meeting(request.form)

        host = current_user
        if host_mode == "teacher":
            teacher_id = request.form.get("host_teacher_id", type=int)
            host = User.query.get(teacher_id) if teacher_id else None
            if not host or host.is_banned or not host.is_approved_teacher:
                flash("Pick an approved teacher to host this session.", "error")
                return _render_new_meeting(request.form)

        guest_ids = {int(x) for x in request.form.getlist("guests") if x.isdigit()}

        if host_mode == "teacher":
            # Shortcut: add the teacher's placed students — all of them, or just
            # one class's worth.
            bulk = request.form.get("bulk_students", "")
            if bulk == "all":
                guest_ids |= {a.student_id for a in
                              StudentTeacherAssignment.query.filter_by(teacher_id=host.id).all()}
            elif bulk.isdigit():
                guest_ids |= {u.id for u in class_roster(host.id, int(bulk))}
        else:
            # Class shortcut (admin-hosted): invite a teacher together with every
            # student the admin has placed with them.
            teacher_id = request.form.get("class_teacher_id", type=int)
            if teacher_id:
                if TeacherProfile.query.filter_by(user_id=teacher_id, status="approved").first():
                    guest_ids.add(teacher_id)
                    for a in StudentTeacherAssignment.query.filter_by(teacher_id=teacher_id).all():
                        guest_ids.add(a.student_id)

        valid_ids = {u.id for u in User.query.filter(User.id.in_(list(guest_ids) or [0]),
                                                      User.is_banned.is_(False)).all()}
        valid_ids.discard(current_user.id)
        valid_ids.discard(host.id)

        if host_mode == "teacher":
            # No guest list needed: the teacher shares the session's student
            # link, and anyone with an account you tick below is invited too.
            found = find_conflict(scheduled_time, minutes, host_id=host.id)
            if found:
                flash(_conflict_message(found), "error")
                return _render_new_meeting(request.form)

        meeting = Meeting(
            title=title[:200], host_id=host.id, scheduled_time=scheduled_time,
            meeting_type=meeting_type, description=description, status="scheduled",
            duration_minutes=minutes,
        )
        db.session.add(meeting)
        db.session.flush()
        for uid in valid_ids:
            db.session.add(MeetingInvite(meeting_id=meeting.id, user_id=uid, source="manual"))
        db.session.commit()
        if host_mode == "teacher":
            flash(f"Session scheduled. {host.name} will host it and share the student link "
                  f"from My lessons; you are not part of it.", "success")
        else:
            flash(f"Session scheduled with {len(valid_ids)} guest(s).", "success")
        return redirect(url_for("admin.meeting_detail", meeting_id=meeting.id))

    return _render_new_meeting({})


@admin_bp.route("/admin/meetings/<int:meeting_id>")
@login_required
@admin_required
def meeting_detail(meeting_id):
    meeting = Meeting.query.get_or_404(meeting_id)
    invited_ids = [i.user_id for i in meeting.invites] + [meeting.host_id]
    attendance = (
        MeetingParticipant.query.filter_by(meeting_id=meeting.id)
        .order_by(MeetingParticipant.joined_at).all()
    )
    came = {r.user_id for r in attendance}
    # Invited but never joined (only meaningful once the session has started).
    absent = [i.user for i in meeting.invites if i.user_id not in came] \
        if meeting.status in ("live", "ended") else []
    link_guests = (
        MeetingGuest.query.filter(MeetingGuest.meeting_id == meeting.id,
                                  MeetingGuest.entered_at.isnot(None))
        .order_by(MeetingGuest.entered_at).all()
    )
    return render_template(
        "admin/meeting_detail.html", meeting=meeting,
        invitable=_invitable_users(exclude_ids=invited_ids),
        attendance=attendance, absent=absent, link_guests=link_guests,
    )


@admin_bp.route("/admin/meetings/<int:meeting_id>/invite", methods=["POST"])
@login_required
@admin_required
def meeting_invite(meeting_id):
    meeting = Meeting.query.get_or_404(meeting_id)
    if meeting.status in ("ended", "cancelled"):
        flash("This session is over — you can't change its guest list.", "error")
        return redirect(url_for("admin.meeting_detail", meeting_id=meeting_id))
    user_id = request.form.get("user_id", type=int)
    user = User.query.get(user_id) if user_id else None
    if not user or user.is_banned or user.id == current_user.id:
        flash("Pick a valid user to invite.", "error")
    elif user.id == meeting.host_id:
        flash(f"{user.name} is the host of this session.", "info")
    elif meeting.is_invited(user):
        flash(f"{user.name} is already invited.", "info")
    else:
        db.session.add(MeetingInvite(meeting_id=meeting.id, user_id=user.id, source="manual"))
        db.session.commit()
        flash(f"{user.name} invited.", "success")
    return redirect(url_for("admin.meeting_detail", meeting_id=meeting_id))


@admin_bp.route("/admin/meetings/<int:meeting_id>/invite/<int:user_id>/remove", methods=["POST"])
@login_required
@admin_required
def meeting_uninvite(meeting_id, user_id):
    invite = MeetingInvite.query.filter_by(meeting_id=meeting_id, user_id=user_id).first_or_404()
    if invite.source == "roster" and invite.meeting.status in ("scheduled", "live"):
        # The class list is the single source of truth for a lesson's roster;
        # removing the invite here would just be undone at the next sync.
        flash("This student is on the class list for this lesson. Change their class or "
              "remove their placement with this teacher instead.", "error")
        return redirect(url_for("admin.meeting_detail", meeting_id=meeting_id))
    db.session.delete(invite)
    db.session.commit()
    flash("Guest removed from the invite list.", "info")
    return redirect(url_for("admin.meeting_detail", meeting_id=meeting_id))


@admin_bp.route("/admin/meetings/<int:meeting_id>/reschedule", methods=["POST"])
@login_required
@admin_required
def meeting_reschedule(meeting_id):
    meeting = Meeting.query.get_or_404(meeting_id)
    new_time = _parse_local_datetime(request.form.get("scheduled_time"))
    minutes = _parse_minutes(request.form.get("duration_minutes")) \
        if request.form.get("duration_minutes") else meeting.length_minutes()
    if meeting.status != "scheduled":
        flash("Only a session that hasn't started can be rescheduled.", "error")
    elif new_time is None:
        flash("Enter a valid date and time.", "error")
    elif minutes is None:
        flash(_LENGTH_ERROR, "error")
    else:
        found = find_conflict(
            new_time, minutes,
            host_id=meeting.host_id if meeting.led_by_teacher() else None,
            class_id=meeting.class_id, ignore_id=meeting.id,
        )
        if found:
            flash(_conflict_message(found), "error")
        else:
            meeting.scheduled_time = new_time
            meeting.duration_minutes = minutes
            db.session.commit()
            flash("Session rescheduled.", "success")
    return redirect(url_for("admin.meeting_detail", meeting_id=meeting_id))


@admin_bp.route("/admin/meetings/<int:meeting_id>/cancel", methods=["POST"])
@login_required
@admin_required
def meeting_cancel(meeting_id):
    meeting = Meeting.query.get_or_404(meeting_id)
    if meeting.status != "scheduled":
        flash("Only a session that hasn't started can be cancelled — the host ends a live one from inside its room.", "error")
    else:
        meeting.status = "cancelled"
        db.session.commit()
        flash("Session cancelled. Guests can no longer enter it.", "info")
    return redirect(url_for("admin.meeting_detail", meeting_id=meeting_id))


@admin_bp.route("/admin/meetings/<int:meeting_id>/cancel-series", methods=["POST"])
@login_required
@admin_required
def meeting_cancel_series(meeting_id):
    """Cancel this lesson and every later, not-yet-started one in its weekly series."""
    meeting = Meeting.query.get_or_404(meeting_id)
    if not meeting.series_id or not meeting.scheduled_time:
        flash("This session isn't part of a repeating series.", "error")
        return redirect(url_for("admin.meeting_detail", meeting_id=meeting_id))
    later = Meeting.query.filter(
        Meeting.series_id == meeting.series_id, Meeting.status == "scheduled",
        Meeting.scheduled_time >= meeting.scheduled_time,
    ).all()
    for m in later:
        m.status = "cancelled"
    db.session.commit()
    flash(f"Cancelled {len(later)} lesson(s) in this series.", "info")
    return redirect(url_for("admin.meeting_detail", meeting_id=meeting_id))


# ---------------------------------------------------------------------------
# Recordings. Every session is recorded automatically; this is where the admin
# reviews them, and where a session whose host disappeared can be closed so
# its recording is saved rather than left hanging.
# ---------------------------------------------------------------------------

@admin_bp.route("/admin/recordings")
@login_required
@admin_required
def recordings():
    import sockets
    import recording_service
    from flask import current_app

    # Safety net: sessions abandoned long ago are closed and their recording saved.
    ended = recording_service.prepare_recordings_page(
        current_app._get_current_object(),
        lambda: Meeting.query.filter(Meeting.status == "ended")
        .order_by(Meeting.ended_at.desc(), Meeting.id.desc()).limit(100),
    )
    live = Meeting.query.filter(Meeting.status == "live").all()
    # "Live" in the database but nobody is hosting it any more (the teacher
    # closed the tab / lost connection without pressing End).
    stuck = [m for m in live if not sockets._host_sid_for_room(m.room_code)]

    def came(m):
        try:
            return len([g for g in m.guests if g.entered_at]) + len(m.participants)
        except Exception:  # noqa: BLE001
            return 0

    used = 0
    for m in ended:
        rec = m.recording
        if rec is not None and not rec.deleted_at and rec.size_bytes:
            used += rec.size_bytes
    return render_template("admin/recordings.html", ended=ended, stuck=stuck, came=came,
                           used_mb=round(used / 1048576),
                           state=recording_service.safe_recording_state)


def _delete_recording_file(rec):
    """Removes one recording's video from storage and marks it deleted. The session
    itself (title, date, attendance) stays. Returns True when the space was freed."""
    import storage
    from flask import current_app
    if rec.deleted_at:
        return True
    bucket = current_app.config["RECORDINGS_BUCKET"]
    ok = storage.delete_object(bucket, rec.filename)
    if not ok:
        try:
            ok = not storage.object_exists(bucket, rec.filename)   # already gone: fine
        except Exception:  # noqa: BLE001
            ok = False
    if not ok:
        return False
    rec.deleted_at = datetime.utcnow()
    rec.finalized = True
    rec.share_enabled = False       # the watch link stops working
    rec.save_note = f"Deleted by {current_user.name} on {rec.deleted_at:%Y-%m-%d}."
    return True


@admin_bp.route("/admin/recordings/delete", methods=["POST"])
@login_required
@admin_required
def recordings_delete():
    """Delete one or several recordings to free storage space (form field: meeting_id, repeated)."""
    from extensions import db
    ids = []
    for raw in request.form.getlist("meeting_id"):
        try:
            ids.append(int(raw))
        except ValueError:
            continue
    if not ids:
        flash("Tick at least one recording to delete.", "info")
        return redirect(url_for("admin.recordings"))
    import recording_service
    done, failed, freed = 0, 0, 0
    for meeting in Meeting.query.filter(Meeting.id.in_(ids)).all():
        rec = meeting.recording
        if rec is None or rec.deleted_at or meeting.status != "ended":
            continue
        if recording_service.safe_recording_state(meeting) == "saving":
            failed += 1          # still being written: not safe to remove yet
            continue
        size = rec.size_bytes or 0
        if _delete_recording_file(rec):
            done += 1
            freed += size
        else:
            failed += 1
    db.session.commit()
    if done:
        mb = round(freed / 1048576)
        flash(f"Deleted {done} recording{'s' if done != 1 else ''}" + (f", freeing about {mb} MB." if mb else "."), "success")
    if failed:
        flash(f"{failed} could not be deleted (still saving, or storage did not respond). Try again in a minute.", "error")
    return redirect(url_for("admin.recordings"))


@admin_bp.route("/admin/recordings/<int:meeting_id>/retry", methods=["POST"])
@login_required
@admin_required
def recording_retry(meeting_id):
    """Try saving a recording again (it arrived but could not be saved the first time)."""
    import recording_service
    import storage
    from extensions import socketio
    from flask import current_app
    meeting = Meeting.query.get_or_404(meeting_id)
    rec = meeting.recording
    if meeting.status != "ended" or rec is None or rec.finalized:
        flash("There is nothing to retry for that session.", "info")
        return redirect(url_for("admin.recordings"))
    app_obj = current_app._get_current_object()
    if rec.source == "server":
        if storage.object_exists(current_app.config["RECORDINGS_BUCKET"], rec.filename):
            rec.finalized = True
            rec.ensure_share_token()
            db.session.commit()
            flash("Found the recording in storage and marked it ready.", "success")
        else:
            flash("The server recorder's file is not in storage, so there is nothing to recover.", "error")
        return redirect(url_for("admin.recordings"))
    socketio.start_background_task(recording_service.finalize_browser_recording, app_obj, meeting.id)
    flash("Saving the recording again. Refresh this page in a minute.", "info")
    return redirect(url_for("admin.recordings"))


@admin_bp.route("/admin/meetings/<int:meeting_id>/force-end", methods=["POST"])
@login_required
@admin_required
def meeting_force_end(meeting_id):
    """Close a live session whose host is gone and save what was recorded."""
    meeting = Meeting.query.get_or_404(meeting_id)
    if meeting.status != "live":
        flash("Only a live session can be closed this way.", "error")
        return redirect(url_for("admin.recordings"))
    from routes.meetings import finish_meeting
    finish_meeting(meeting)
    if meeting.recording:
        flash(f"\"{meeting.title}\" was closed. Its recording is being saved and will show as Saved in a moment.", "success")
    else:
        flash(f"\"{meeting.title}\" was closed, but no recording had been received for it.", "info")
    return redirect(url_for("admin.recordings"))


# ---------------------------------------------------------------------------
# Classes (year groups) — each student is in one. A timetabled lesson is for
# one class, so Year 7 and Year 8 can share a teacher and a subject and still
# have separate lessons, and Bridging students are their own group.
# ---------------------------------------------------------------------------

def _class_name_taken(name, ignore_id=None):
    q = SchoolClass.query.filter(func.lower(SchoolClass.name) == name.lower())
    if ignore_id:
        q = q.filter(SchoolClass.id != ignore_id)
    return q.first() is not None


@admin_bp.route("/admin/classes")
@login_required
@admin_required
def classes():
    all_classes = SchoolClass.query.order_by(SchoolClass.sort_order, SchoolClass.name).all()
    student_counts = dict(
        db.session.query(StudentProfile.class_id, func.count(StudentProfile.id))
        .filter(StudentProfile.status == "approved", StudentProfile.class_id.isnot(None))
        .group_by(StudentProfile.class_id).all()
    )
    lesson_counts = dict(
        db.session.query(Meeting.class_id, func.count(Meeting.id))
        .filter(Meeting.class_id.isnot(None), Meeting.status == "scheduled")
        .group_by(Meeting.class_id).all()
    )
    return render_template("admin/classes.html", classes=all_classes,
                           student_counts=student_counts, lesson_counts=lesson_counts)


@admin_bp.route("/admin/classes/create", methods=["POST"])
@login_required
@admin_required
def class_create():
    name = request.form.get("name", "").strip()[:60]
    if not name:
        flash("Give the class a name, e.g. \"Year 8\" or \"Bridging\".", "error")
    elif _class_name_taken(name):
        flash(f"There is already a class called \"{name}\".", "error")
    else:
        last = db.session.query(func.max(SchoolClass.sort_order)).scalar()
        db.session.add(SchoolClass(name=name, sort_order=(last or 0) + 1))
        db.session.commit()
        flash(f"Class \"{name}\" added.", "success")
    return redirect(url_for("admin.classes"))


@admin_bp.route("/admin/classes/<int:class_id>/rename", methods=["POST"])
@login_required
@admin_required
def class_rename(class_id):
    cls = SchoolClass.query.get_or_404(class_id)
    name = request.form.get("name", "").strip()[:60]
    if not name:
        flash("A class needs a name.", "error")
    elif _class_name_taken(name, ignore_id=cls.id):
        flash(f"There is already a class called \"{name}\".", "error")
    else:
        cls.name = name
        db.session.commit()
        flash("Class renamed.", "success")
    return redirect(url_for("admin.classes"))


@admin_bp.route("/admin/classes/<int:class_id>/toggle", methods=["POST"])
@login_required
@admin_required
def class_toggle(class_id):
    """Archive/restore. Classes are never deleted so past lessons keep their label."""
    cls = SchoolClass.query.get_or_404(class_id)
    cls.is_active = not cls.is_active
    db.session.commit()
    flash(f"\"{cls.name}\" {'restored' if cls.is_active else 'archived'}.", "info")
    return redirect(url_for("admin.classes"))


@admin_bp.route("/admin/students/<int:user_id>/class", methods=["POST"])
@login_required
@admin_required
def set_student_class(user_id):
    profile = StudentProfile.query.filter_by(user_id=user_id).first_or_404()
    new_id = request.form.get("class_id", type=int)
    if new_id and not SchoolClass.query.get(new_id):
        flash("That class doesn't exist.", "error")
        return redirect(url_for("admin.placements"))
    old_id = profile.class_id
    profile.class_id = new_id or None
    db.session.flush()
    # Lessons for the class they left lose them; lessons for the new class gain them.
    for cid in {old_id, profile.class_id} - {None}:
        resync_rosters(class_id=cid)
    db.session.commit()
    flash(f"{profile.user.name} is now in {profile.class_label()}." if profile.class_id
          else f"{profile.user.name} was taken out of their class.", "success")
    return redirect(url_for("admin.placements", class_id=request.form.get("back_class", type=int)))


# ---------------------------------------------------------------------------
# Timetable — the admin prepares lessons: class + teacher + subject + time
# (optionally repeating weekly). They are ordinary sessions, hosted by the
# teacher, whose guest list is exactly the students of THAT class placed with
# THAT teacher. The admin doesn't open, admit or attend.
# ---------------------------------------------------------------------------

MAX_REPEAT_WEEKS = 40
# The timetable is written in school time (East Africa Time, no daylight saving).
# Lessons are stored in UTC like every other session.
SCHOOL_OFFSET = timedelta(hours=3)
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


@admin_bp.route("/admin/timetable")
@login_required
@admin_required
def timetable():
    timetables = active_classes()
    class_id = request.args.get("class_id", type=int)
    has_other = Meeting.query.filter(Meeting.class_id.is_(None), Meeting.meeting_type == "class",
                                     Meeting.status.in_(["scheduled", "live"])).first() is not None
    current = next((c for c in timetables if c.id == class_id), None)
    if current is None and not (class_id == 0 and has_other):
        current = timetables[0] if timetables else None
    if current:
        class_id = current.id
        q = Meeting.query.filter(Meeting.class_id == current.id)
    else:
        class_id = 0
        q = Meeting.query.filter(Meeting.class_id.is_(None), Meeting.meeting_type == "class")
    upcoming = q.filter(Meeting.status.in_(["scheduled", "live"]),
                        Meeting.scheduled_time.isnot(None)).all()
    # Leave out lessons whose time has passed without being started.
    upcoming = [m for m in upcoming if m.status == "live" or m.ends_at() > datetime.utcnow()]
    upcoming.sort(key=lambda m: m.scheduled_time)
    # One entry per weekly slot, pointing at its next lesson.
    slots = {}
    for m in upcoming:
        local = m.scheduled_time + SCHOOL_OFFSET
        key = (local.weekday(), local.strftime("%H:%M"), m.class_id, m.host_id, m.subject)
        slot = slots.setdefault(key, {"day": key[0], "time": key[1], "lesson": m, "live": None})
        if m.status == "live":
            slot["live"] = m
        elif slot["lesson"].status == "live":
            slot["lesson"] = m
    days = [(name, sorted((s for s in slots.values() if s["day"] == i), key=lambda s: s["time"]))
            for i, name in enumerate(DAY_NAMES)]
    return render_template(
        "admin/timetable.html", days=days, total=len(slots),
        timetables=timetables, current=current, class_id=class_id, has_other=has_other,
        summary=_period_summary(current), teachers=_approved_teachers(),
        default_start=(datetime.utcnow() + SCHOOL_OFFSET).date(),
    )


@admin_bp.route("/admin/timetable/teacher/<int:user_id>/colour", methods=["POST"])
@login_required
@admin_required
def teacher_colour(user_id):
    """Set or clear the colour a teacher's lessons show in on the class timetables."""
    profile = TeacherProfile.query.filter_by(user_id=user_id).first_or_404()
    colour = request.form.get("colour", "").strip().lower()
    if request.form.get("clear"):
        profile.colour = None
    elif re.fullmatch(r"#[0-9a-f]{6}", colour):
        profile.colour = colour
    else:
        flash("Pick a colour from the colour box.", "error")
    db.session.commit()
    return redirect(url_for("admin.timetable", class_id=request.form.get("class_id", type=int)))


@admin_bp.route("/admin/timetable/<int:meeting_id>/edit", methods=["GET", "POST"])
@login_required
@admin_required
def timetable_edit(meeting_id):
    """Change a weekly lesson: this one and every later one. Student links stay the same."""
    lesson = Meeting.query.get_or_404(meeting_id)
    if lesson.status != "scheduled" or not lesson.scheduled_time:
        flash("Only a lesson that hasn't started can be edited.", "error")
        return redirect(url_for("admin.timetable"))
    old = lesson.scheduled_time + SCHOOL_OFFSET

    def render():
        return render_template(
            "admin/timetable_edit.html", lesson=lesson, day_names=DAY_NAMES,
            day=old.weekday(), start_time=old.strftime("%H:%M"),
            classes=active_classes(), teachers=_approved_teachers(),
        )

    if request.method == "GET":
        return render()

    form = request.form
    cls = SchoolClass.query.get(form.get("class_id", type=int) or 0)
    teacher = User.query.get(form.get("teacher_id", type=int) or 0)
    subject = form.get("subject", "").strip()[:120]
    day = form.get("day", type=int)
    minutes = _parse_minutes(form.get("duration_minutes"))
    try:
        clock = datetime.strptime(form.get("start_time", ""), "%H:%M").time()
    except ValueError:
        clock = None
    if not teacher or teacher.is_banned or not teacher.is_approved_teacher:
        flash("Pick an approved teacher.", "error")
    elif minutes is None or minutes < MIN_LESSON_MINUTES:
        flash(_SHORT_LESSON, "error")
    elif not subject or clock is None or day not in range(7):
        flash("Fill in the subject, day and start time.", "error")
    else:
        lessons = [lesson]
        if lesson.series_id:
            lessons = Meeting.query.filter(
                Meeting.series_id == lesson.series_id, Meeting.status == "scheduled",
                Meeting.scheduled_time >= lesson.scheduled_time,
            ).order_by(Meeting.scheduled_time).all()
        shift = timedelta()
        if (day, clock) != (old.weekday(), old.time().replace(second=0, microsecond=0)):
            new = datetime.combine(old.date() + timedelta(days=day - old.weekday()), clock)
            if new <= datetime.utcnow() + SCHOOL_OFFSET:
                new += timedelta(weeks=1)
            shift = new - old
        class_id = cls.id if cls else None
        # Set these lessons aside so they don't clash with themselves.
        for m in lessons:
            m.status = "cancelled"
        found = None
        for m in lessons:
            found = find_conflict(m.scheduled_time + shift, minutes, host_id=teacher.id, class_id=class_id)
            if found:
                break
        if found:
            message = _conflict_message(found)
            db.session.rollback()
            flash(message + " Nothing was changed.", "error")
            return redirect(url_for("admin.timetable_edit", meeting_id=meeting_id,
                                    back=request.args.get("back")))
        for m in lessons:
            m.status = "scheduled"
            m.scheduled_time += shift
            m.host_id, m.class_id = teacher.id, class_id
            m.subject, m.duration_minutes = subject, minutes
            m.title = f"{subject} · {cls.name if cls else teacher.name}"
        db.session.flush()
        for m in lessons:
            db.session.expire(m)
            sync_lesson_roster(m)
        _fit_to_period(cls)
        db.session.commit()
        flash("Timetable updated. The student link stays the same.", "success")
        return _after_change(class_id, teacher.id)
    return render()


@admin_bp.route("/admin/timetable/<int:meeting_id>/delete", methods=["POST"])
@login_required
@admin_required
def timetable_delete(meeting_id):
    """Take a weekly lesson off the timetable (every week not yet started)."""
    lesson = Meeting.query.get_or_404(meeting_id)
    lessons = [lesson]
    if lesson.series_id:
        lessons = Meeting.query.filter(Meeting.series_id == lesson.series_id).all()
    removed = [m for m in lessons if m.status == "scheduled"]
    for m in removed:
        m.status = "cancelled"
    db.session.commit()
    flash("Lesson removed from the timetable." if removed else "Nothing to remove.", "info")
    return _after_change(lesson.class_id, lesson.host_id)


def _period_bounds(cls):
    """(start, end) of a timetable's period as stored (UTC) times."""
    midnight = datetime.min.time()
    return (datetime.combine(cls.starts_on, midnight) - SCHOOL_OFFSET,
            datetime.combine(cls.ends_on(), midnight) - SCHOOL_OFFSET)


def _fit_to_period(cls):
    """Make each weekly lesson on this timetable stop when its period ends."""
    if not cls or not cls.ends_on():
        return
    end = _period_bounds(cls)[1]
    now = datetime.utcnow()
    by_series = {}
    for m in Meeting.query.filter_by(class_id=cls.id).order_by(Meeting.scheduled_time).all():
        if m.series_id and m.scheduled_time:
            by_series.setdefault(m.series_id, []).append(m)
    added = []
    for series_id, lessons in by_series.items():
        coming = [m for m in lessons if m.status == "scheduled" and m.scheduled_time > now]
        if not coming:
            continue
        last = coming[-1]
        for m in coming:
            if m.scheduled_time >= end:
                m.status = "cancelled"
        later = {m.scheduled_time: m for m in lessons if m.scheduled_time > last.scheduled_time}
        t = last.scheduled_time + timedelta(weeks=1)
        while t < end:
            if t in later:
                if later[t].status == "cancelled":
                    later[t].status = "scheduled"
            else:
                m = Meeting(title=last.title, host_id=last.host_id, scheduled_time=t, meeting_type="class",
                            description=last.description, status="scheduled", class_id=cls.id,
                            subject=last.subject, duration_minutes=last.duration_minutes, series_id=series_id)
                db.session.add(m)
                added.append(m)
            t += timedelta(weeks=1)
    db.session.flush()
    for m in added:
        sync_lesson_roster(m)


def _period_summary(cls):
    if not cls or not cls.ends_on():
        return None
    start, end = _period_bounds(cls)
    now = datetime.utcnow()
    rows = Meeting.query.filter(Meeting.class_id == cls.id, Meeting.scheduled_time >= start,
                                Meeting.scheduled_time < end, Meeting.status != "cancelled").all()
    held = sum(m.status == "ended" for m in rows)
    coming = sum(m.status == "live" or (m.status == "scheduled" and m.ends_at() > now) for m in rows)
    return {"total": len(rows), "held": held, "coming": coming, "missed": len(rows) - held - coming,
            "last_day": cls.ends_on() - timedelta(days=1)}


@admin_bp.route("/admin/timetable/<int:class_id>/period", methods=["POST"])
@login_required
@admin_required
def timetable_period(class_id):
    cls = SchoolClass.query.get_or_404(class_id)
    months = request.form.get("months", type=int)
    try:
        starts_on = datetime.strptime(request.form.get("starts_on", ""), "%Y-%m-%d").date()
    except ValueError:
        starts_on = None
    if not cls.has_period() or starts_on is None or not months or not 1 <= months <= 24:
        flash("Enter a start date and between 1 and 24 months.", "error")
    else:
        cls.months, cls.starts_on = months, starts_on
        _fit_to_period(cls)
        db.session.commit()
        flash(f"{cls.name} now runs for {months} month(s).", "success")
    return redirect(url_for("admin.timetable", class_id=cls.id))


MIN_LESSON_MINUTES = 55
_SHORT_LESSON = f"A lesson must be at least {MIN_LESSON_MINUTES} minutes."


@admin_bp.route("/admin/timetable/teacher", methods=["GET", "POST"])
@login_required
@admin_required
def timetable_teacher():
    """One teacher's week across every timetable, and several lessons added at once."""
    teachers = _approved_teachers()
    teacher_id = request.values.get("teacher_id", type=int)
    teacher = next((t for t in teachers if t.id == teacher_id), None)
    fields = ("class_id", "day", "start_time", "subject", "minutes")
    entered = [dict(zip(fields, row)) for row in zip(*(request.form.getlist(f) for f in fields))]

    def render():
        cells, times = {}, set()
        if teacher:
            now = datetime.utcnow()
            rows = Meeting.query.filter(
                Meeting.host_id == teacher.id, Meeting.status.in_(["scheduled", "live"]),
                Meeting.scheduled_time.isnot(None),
                db.or_(Meeting.class_id.isnot(None), Meeting.meeting_type == "class"),
            ).order_by(Meeting.scheduled_time).all()
            seen = set()
            for m in rows:
                if m.status != "live" and m.ends_at() <= now:
                    continue
                local = m.scheduled_time + SCHOOL_OFFSET
                key = (local.strftime("%H:%M"), local.weekday(), m.class_id, m.subject)
                if key not in seen:
                    seen.add(key)
                    times.add(key[0])
                    cells.setdefault(key[:2], []).append(m)
        return render_template(
            "admin/timetable_teacher.html", teachers=teachers, teacher=teacher,
            classes=active_classes(), day_names=DAY_NAMES, cells=cells, times=sorted(times),
            entered=entered, min_minutes=MIN_LESSON_MINUTES,
        )

    if request.method == "GET" or not teacher:
        return render()

    wanted = []
    for number, row in enumerate(entered, 1):
        if not row["class_id"] and not row["start_time"] and not row["subject"].strip():
            continue  # an empty row
        cls = next((c for c in active_classes() if str(c.id) == row["class_id"]), None)
        subject = row["subject"].strip()[:120]
        minutes = _parse_minutes(row["minutes"])
        try:
            clock = datetime.strptime(row["start_time"], "%H:%M").time()
            day = int(row["day"])
        except ValueError:
            clock = day = None
        if not cls or not subject or clock is None or day not in range(7):
            flash(f"Row {number}: choose the timetable, day, start time and subject.", "error")
            return render()
        if minutes is None or minutes < MIN_LESSON_MINUTES:
            flash(f"Row {number}: {_SHORT_LESSON}", "error")
            return render()
        wanted.append((number, cls, day, clock, subject, minutes))
    if not wanted:
        flash("Fill in at least one row.", "error")
        return render()

    now = datetime.utcnow() + SCHOOL_OFFSET
    created = []
    for number, cls, day, clock, subject, minutes in wanted:
        first = datetime.combine(now.date() + timedelta(days=(day - now.weekday()) % 7), clock)
        if first <= now:
            first += timedelta(weeks=1)
        times = [first + timedelta(weeks=i) - SCHOOL_OFFSET for i in range(MAX_REPEAT_WEEKS)]
        if cls.ends_on():
            times = [t for t in times if t < _period_bounds(cls)[1]]
        problem = None if times else f"the {cls.name} period is over."
        for t in times:
            # Earlier rows are already flushed, so rows are checked against each other too.
            found = find_conflict(t, minutes, host_id=teacher.id, class_id=cls.id)
            if found:
                problem = _conflict_message(found)
                break
        if problem:
            db.session.rollback()
            flash(f"Row {number} ({DAY_NAMES[day]} {clock:%H:%M}): {problem} Nothing was saved.", "error")
            return render()
        series_id = secrets.token_hex(6)
        for t in times:
            m = Meeting(title=f"{subject} · {cls.name}", host_id=teacher.id, scheduled_time=t,
                        meeting_type="class", status="scheduled", class_id=cls.id, subject=subject,
                        duration_minutes=minutes, series_id=series_id)
            db.session.add(m)
            created.append(m)
        db.session.flush()
    for m in created:
        sync_lesson_roster(m)
    db.session.commit()
    flash(f"Saved {len(wanted)} weekly lesson(s) for {teacher.name}.", "success")
    return redirect(url_for("admin.timetable_teacher", teacher_id=teacher.id))


def _after_change(class_id, teacher_id):
    """Go back to whichever timetable the admin came from."""
    if request.args.get("back") == "teacher":
        return redirect(url_for("admin.timetable_teacher", teacher_id=teacher_id))
    return redirect(url_for("admin.timetable", class_id=class_id or 0))


@admin_bp.route("/admin/timetable/create", methods=["POST"])
@login_required
@admin_required
def timetable_create():
    """A named timetable, e.g. Year 8 or Bridging (stored as a class)."""
    name = request.form.get("name", "").strip()[:60]
    if not name:
        flash("Give the timetable a name, e.g. Year 8.", "error")
        return redirect(url_for("admin.timetable"))
    cls = SchoolClass.query.filter(func.lower(SchoolClass.name) == name.lower()).first()
    if cls:
        cls.is_active = True
    else:
        last = db.session.query(func.max(SchoolClass.sort_order)).scalar()
        cls = SchoolClass(name=name, sort_order=(last or 0) + 1)
        db.session.add(cls)
    db.session.commit()
    flash(f"{cls.name} timetable is ready.", "success")
    return redirect(url_for("admin.timetable", class_id=cls.id))


@admin_bp.route("/admin/timetable/<int:class_id>/rename", methods=["POST"])
@login_required
@admin_required
def timetable_rename(class_id):
    cls = SchoolClass.query.get_or_404(class_id)
    name = request.form.get("name", "").strip()[:60]
    if not name or _class_name_taken(name, ignore_id=cls.id):
        flash("Enter a name that no other timetable uses.", "error")
    else:
        cls.name = name
        for m in Meeting.query.filter_by(class_id=cls.id, status="scheduled").all():
            m.title = f"{m.subject} · {name}"
        db.session.commit()
        flash("Timetable renamed.", "success")
    return redirect(url_for("admin.timetable", class_id=cls.id))


@admin_bp.route("/admin/timetable/<int:class_id>/remove", methods=["POST"])
@login_required
@admin_required
def timetable_remove(class_id):
    """Hide a timetable and cancel its coming lessons. Past records are kept."""
    cls = SchoolClass.query.get_or_404(class_id)
    cls.is_active = False
    for m in Meeting.query.filter_by(class_id=cls.id, status="scheduled").all():
        m.status = "cancelled"
    db.session.commit()
    flash(f"{cls.name} timetable deleted.", "info")
    return redirect(url_for("admin.timetable"))


@admin_bp.route("/admin/timetable/new", methods=["GET", "POST"])
@login_required
@admin_required
def timetable_new():
    def render(form):
        return render_template(
            "admin/timetable_new.html", form=form, classes=active_classes(),
            teachers=_approved_teachers(), day_names=DAY_NAMES,
            default_minutes=DEFAULT_SESSION_MINUTES,
        )

    if request.method == "GET":
        return render(request.args)

    form = request.form
    cls = SchoolClass.query.get(form.get("class_id", type=int) or 0)
    teacher = User.query.get(form.get("teacher_id", type=int) or 0)
    subject = form.get("subject", "").strip()[:120]
    try:
        clock = datetime.strptime(form.get("start_time", ""), "%H:%M").time()
    except ValueError:
        clock = None
    picked = sorted({int(d) for d in form.getlist("days") if d in list("0123456")})
    minutes = _parse_minutes(form.get("duration_minutes"))

    if form.get("class_id") and (not cls or not cls.is_active):
        flash("Pick a class.", "error")
    elif not teacher or teacher.is_banned or not teacher.is_approved_teacher:
        flash("Pick an approved teacher.", "error")
    elif not subject:
        flash("Enter the subject being taught.", "error")
    elif not picked:
        flash("Tick at least one day of the week.", "error")
    elif clock is None:
        flash("Enter the start time.", "error")
    elif minutes is None or minutes < MIN_LESSON_MINUTES:
        flash(_SHORT_LESSON, "error")
    else:
        now = datetime.utcnow() + SCHOOL_OFFSET
        slot_times = []  # one list of weekly lessons per ticked day
        for day in picked:
            first = datetime.combine(now.date() + timedelta(days=(day - now.weekday()) % 7), clock)
            if first <= now:
                first += timedelta(weeks=1)
            slot_times.append([first + timedelta(weeks=i) - SCHOOL_OFFSET for i in range(MAX_REPEAT_WEEKS)])
        if cls and cls.ends_on():
            end = _period_bounds(cls)[1]
            slot_times = [[t for t in slot if t < end] for slot in slot_times]
        times = [t for slot in slot_times for t in slot]
        if not times:
            flash("This timetable's period is over. Change its start date or months first.", "error")
            return render(form)
        class_id = cls.id if cls else None
        for t in times:
            found = find_conflict(t, minutes, host_id=teacher.id, class_id=class_id)
            if found:
                flash(_conflict_message(found) + " Nothing was added.", "error")
                return render(form)

        title = form.get("title", "").strip()[:200] or f"{subject} · {cls.name if cls else teacher.name}"
        description = form.get("description", "").strip() or None
        # Each day is its own series, so one day can be removed without the others.
        series = []
        for slot in slot_times:
            sid = secrets.token_hex(6)
            series += [(sid, t) for t in slot]
        created = []
        for series_id, t in series:
            m = Meeting(
                title=title, host_id=teacher.id, scheduled_time=t, meeting_type="class",
                description=description, status="scheduled", class_id=class_id,
                subject=subject, duration_minutes=minutes, series_id=series_id,
            )
            db.session.add(m)
            created.append(m)
        db.session.flush()
        for m in created:
            sync_lesson_roster(m)
        db.session.commit()

        roster = class_roster(teacher.id, class_id) if cls else []
        flash(f"Added to the timetable every {', '.join(DAY_NAMES[d] for d in picked)} at {clock:%H:%M}: {cls.name if cls else 'No class'} · {subject} with {teacher.name}. "
              f"{teacher.name} starts each lesson from My lessons and shares its student link.", "success")
        if roster:
            flash(f"{len(roster)} student account(s) placed with {teacher.name} are also on the guest list.", "info")
        return redirect(url_for("admin.timetable", class_id=class_id or 0))
    return render(form)


# ---------------------------------------------------------------------------
# Requests — people ask, the admin decides. Approval creates the session.
# ---------------------------------------------------------------------------

@admin_bp.route("/admin/requests")
@login_required
@admin_required
def requests_queue():
    pending = (
        MeetingRequest.query.filter_by(status="pending")
        .order_by(MeetingRequest.created_at.asc()).all()
    )
    decided = (
        MeetingRequest.query.filter(MeetingRequest.status.in_(["approved", "declined", "cancelled"]))
        .order_by(MeetingRequest.created_at.desc()).limit(30).all()
    )
    return render_template("admin/requests.html", pending=pending, decided=decided)


@admin_bp.route("/admin/requests/<int:request_id>/approve", methods=["POST"])
@login_required
@admin_required
def request_approve(request_id):
    req = MeetingRequest.query.get_or_404(request_id)
    if req.status != "pending":
        flash("That request has already been handled.", "error")
        return redirect(url_for("admin.requests_queue"))

    scheduled_time = _parse_local_datetime(request.form.get("scheduled_time"))
    if scheduled_time is None:
        flash("Set the date and time for the session before approving.", "error")
        return redirect(url_for("admin.requests_queue"))

    title = request.form.get("title", "").strip() or f"{req.kind_label()}: {req.topic}"
    meeting = Meeting(
        title=title[:200], host_id=current_user.id, scheduled_time=scheduled_time,
        meeting_type="meeting" if req.kind == "meeting" else "consultation",
        description=req.details, status="scheduled",
    )
    db.session.add(meeting)
    db.session.flush()
    db.session.add(MeetingInvite(meeting_id=meeting.id, user_id=req.requester_id))

    req.status = "approved"
    req.meeting_id = meeting.id
    req.admin_note = request.form.get("admin_note", "").strip() or None
    req.decided_at = datetime.utcnow()
    req.decided_by_id = current_user.id
    db.session.commit()
    flash(f"Approved. {req.requester.name} can now enter the session at the scheduled time.", "success")
    return redirect(url_for("admin.requests_queue"))


@admin_bp.route("/admin/requests/<int:request_id>/decline", methods=["POST"])
@login_required
@admin_required
def request_decline(request_id):
    req = MeetingRequest.query.get_or_404(request_id)
    if req.status != "pending":
        flash("That request has already been handled.", "error")
        return redirect(url_for("admin.requests_queue"))
    req.status = "declined"
    req.admin_note = request.form.get("admin_note", "").strip() or None
    req.decided_at = datetime.utcnow()
    req.decided_by_id = current_user.id
    db.session.commit()
    flash("Request declined.", "info")
    return redirect(url_for("admin.requests_queue"))


# ---------------------------------------------------------------------------
# Announcements & school calendar — the admin posts; audiences see them.
# ---------------------------------------------------------------------------

@admin_bp.route("/admin/announcements", methods=["GET", "POST"])
@login_required
@admin_required
def announcements():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        audience = request.form.get("audience", "all")
        if audience not in {k for k, _ in ANNOUNCEMENT_AUDIENCES}:
            audience = "all"
        if not title:
            flash("An announcement needs a title.", "error")
        else:
            db.session.add(Announcement(
                title=title[:200],
                body=request.form.get("body", "").strip() or None,
                audience=audience,
                event_date=_parse_local_datetime(request.form.get("event_date")),
                created_by_id=current_user.id,
            ))
            db.session.commit()
            flash("Announcement posted.", "success")
        return redirect(url_for("admin.announcements"))

    items = Announcement.query.order_by(Announcement.created_at.desc()).limit(50).all()
    return render_template("admin/announcements.html", items=items, audiences=ANNOUNCEMENT_AUDIENCES)


@admin_bp.route("/admin/announcements/<int:announcement_id>/delete", methods=["POST"])
@login_required
@admin_required
def announcement_delete(announcement_id):
    item = Announcement.query.get_or_404(announcement_id)
    db.session.delete(item)
    db.session.commit()
    flash("Announcement removed.", "info")
    return redirect(url_for("admin.announcements"))


# ---------------------------------------------------------------------------
# Teacher verification queue — admin-only approval
# ---------------------------------------------------------------------------

@admin_bp.route("/admin/teachers")
@login_required
@admin_required
def teacher_queue():
    pending = (
        TeacherProfile.query.filter_by(status="pending")
        .order_by(TeacherProfile.submitted_at.asc()).all()
    )
    reviewed = (
        TeacherProfile.query.filter(TeacherProfile.status.in_(["approved", "rejected"]))
        .order_by(TeacherProfile.reviewed_at.desc()).limit(30).all()
    )
    return render_template("admin/teacher_queue.html", pending=pending, reviewed=reviewed)


@admin_bp.route("/admin/teachers/<int:profile_id>")
@login_required
@admin_required
def teacher_review(profile_id):
    profile = TeacherProfile.query.get_or_404(profile_id)
    return render_template("admin/teacher_review.html", profile=profile)


@admin_bp.route("/admin/teachers/<int:profile_id>/approve", methods=["POST"])
@login_required
@admin_required
def teacher_approve(profile_id):
    profile = TeacherProfile.query.get_or_404(profile_id)
    profile.status = "approved"
    profile.review_note = None
    profile.reviewed_at = datetime.utcnow()
    profile.reviewed_by_id = current_user.id
    db.session.commit()
    flash(f"{profile.user.name} is now a verified teacher.", "success")
    return redirect(url_for("admin.teacher_queue"))


@admin_bp.route("/admin/teachers/<int:profile_id>/reject", methods=["POST"])
@login_required
@admin_required
def teacher_reject(profile_id):
    profile = TeacherProfile.query.get_or_404(profile_id)
    profile.status = "rejected"
    profile.review_note = request.form.get("review_note", "").strip()
    profile.reviewed_at = datetime.utcnow()
    profile.reviewed_by_id = current_user.id
    db.session.commit()
    flash(f"{profile.user.name}'s application was rejected.", "info")
    return redirect(url_for("admin.teacher_queue"))


@admin_bp.route("/admin/teachers/<int:profile_id>/set-type", methods=["POST"])
@login_required
@admin_required
def teacher_set_type(profile_id):
    profile = TeacherProfile.query.get_or_404(profile_id)
    new_type = request.form.get("teacher_type")
    if new_type in ("official", "independent"):
        profile.teacher_type = new_type
        db.session.commit()
        flash(f"{profile.user.name} is now marked as an {new_type} teacher.", "success")
    return redirect(url_for("admin.teacher_review", profile_id=profile_id))


@admin_bp.route("/admin/teacher-documents/<int:document_id>")
@login_required
def view_teacher_document(document_id):
    doc = TeacherVerificationDocument.query.get_or_404(document_id)
    profile = doc.profile
    if not (current_user.is_admin or profile.user_id == current_user.id):
        abort(403)

    bucket = current_app.config["VERIFICATION_BUCKET"]
    url = storage.signed_url(bucket, doc.stored_filename, expires_in=60)
    if url:
        return redirect(url)

    local_dir = current_app.config["VERIFICATION_DOCS_DIR"]
    return send_from_directory(local_dir, doc.stored_filename, as_attachment=False)


# ---------------------------------------------------------------------------
# Student admission queue — same review flow as teachers
# ---------------------------------------------------------------------------

@admin_bp.route("/admin/students")
@login_required
@admin_required
def student_queue():
    pending = (
        StudentProfile.query.filter_by(status="pending")
        .order_by(StudentProfile.submitted_at.asc()).all()
    )
    reviewed = (
        StudentProfile.query.filter(StudentProfile.status.in_(["approved", "rejected"]))
        .order_by(StudentProfile.reviewed_at.desc()).limit(30).all()
    )
    return render_template("admin/student_queue.html", pending=pending, reviewed=reviewed)


@admin_bp.route("/admin/students/<int:profile_id>")
@login_required
@admin_required
def student_review(profile_id):
    profile = StudentProfile.query.get_or_404(profile_id)
    classes_ = active_classes()
    # A bridging applicant most likely belongs in the Bridging class.
    suggested = profile.class_id
    if not suggested and profile.desired_stage == "bridging":
        suggested = next((c.id for c in classes_ if c.name.lower() == "bridging"), None)
    return render_template("admin/student_review.html", profile=profile,
                           classes=classes_, suggested_class_id=suggested)


@admin_bp.route("/admin/students/<int:profile_id>/approve", methods=["POST"])
@login_required
@admin_required
def student_approve(profile_id):
    profile = StudentProfile.query.get_or_404(profile_id)
    class_id = request.form.get("class_id", type=int)
    if class_id and SchoolClass.query.get(class_id):
        profile.class_id = class_id
    profile.status = "approved"
    profile.review_note = None
    profile.reviewed_at = datetime.utcnow()
    profile.reviewed_by_id = current_user.id
    db.session.commit()
    if profile.class_id:
        flash(f"{profile.user.name} is now an enrolled student in {profile.class_label()}.", "success")
    else:
        flash(f"{profile.user.name} is now an enrolled student. Set their class before placing them.", "success")
    return redirect(url_for("admin.student_queue"))


@admin_bp.route("/admin/students/<int:profile_id>/reject", methods=["POST"])
@login_required
@admin_required
def student_reject(profile_id):
    profile = StudentProfile.query.get_or_404(profile_id)
    profile.status = "rejected"
    profile.review_note = request.form.get("review_note", "").strip()
    profile.reviewed_at = datetime.utcnow()
    profile.reviewed_by_id = current_user.id
    db.session.commit()
    flash(f"{profile.user.name}'s application was rejected.", "info")
    return redirect(url_for("admin.student_queue"))


@admin_bp.route("/admin/student-documents/<int:document_id>")
@login_required
def view_student_document(document_id):
    doc = StudentVerificationDocument.query.get_or_404(document_id)
    profile = doc.profile
    if not (current_user.is_admin or profile.user_id == current_user.id):
        abort(403)

    bucket = current_app.config["VERIFICATION_BUCKET"]
    url = storage.signed_url(bucket, doc.stored_filename, expires_in=60)
    if url:
        return redirect(url)

    local_dir = current_app.config["VERIFICATION_DOCS_DIR"]
    return send_from_directory(local_dir, doc.stored_filename, as_attachment=False)


# ---------------------------------------------------------------------------
# Placements — admin-only. This is the ONLY way a student gets connected to
# a teacher; students can't browse-and-book a teacher for school purposes.
# ---------------------------------------------------------------------------

@admin_bp.route("/admin/placements")
@login_required
@admin_required
def placements():
    all_classes = SchoolClass.query.order_by(SchoolClass.sort_order, SchoolClass.name).all()
    # ?class_id=<id> narrows the student list and placements to one class;
    # -1 means "students with no class yet".
    class_filter = request.args.get("class_id", type=int)

    students_q = (
        StudentProfile.query.filter_by(status="approved")
        .join(User, StudentProfile.user_id == User.id).order_by(User.name)
    )
    if class_filter == -1:
        students_q = students_q.filter(StudentProfile.class_id.is_(None))
    elif class_filter:
        students_q = students_q.filter(StudentProfile.class_id == class_filter)
    approved_students = students_q.all()
    all_approved = StudentProfile.query.filter_by(status="approved").all()

    approved_teachers = (
        TeacherProfile.query.filter_by(status="approved")
        .join(User, TeacherProfile.user_id == User.id).order_by(User.name).all()
    )
    existing = StudentTeacherAssignment.query.order_by(StudentTeacherAssignment.created_at.desc()).all()

    # Who is placed with whom, so the lists can show it at a glance — and, per
    # teacher, split by class: the same teacher's Year 7s and Year 8s are
    # different groups.
    teachers_of = {}   # student user_id -> [teacher User]
    class_names = {c.id: c.name for c in all_classes}
    grouped = {}       # teacher user_id -> {class_id|None: [student User]}
    for a in existing:
        teachers_of.setdefault(a.student_id, []).append(a.teacher)
        sp = a.student.student_profile
        grouped.setdefault(a.teacher_id, {}).setdefault(sp.class_id if sp else None, []).append(a.student)
    teacher_groups = {
        tid: sorted(
            [(class_names.get(cid, "No class yet"), cid, users) for cid, users in by_class.items()],
            key=lambda g: (g[1] is None, g[0]),
        )
        for tid, by_class in grouped.items()
    }

    def in_filter(a):
        sp = a.student.student_profile
        cid = sp.class_id if sp else None
        if class_filter == -1:
            return cid is None
        return not class_filter or cid == class_filter

    return render_template(
        "admin/placements.html",
        students=approved_students, teachers=approved_teachers,
        assignments=[a for a in existing if in_filter(a)],
        teachers_of=teachers_of, teacher_groups=teacher_groups,
        classes=all_classes, class_filter=class_filter,
        unplaced_count=sum(1 for s_ in all_approved if s_.user_id not in teachers_of),
        unclassed_count=sum(1 for s_ in all_approved if s_.class_id is None),
        preselect_student=request.args.get("student", type=int),
        preselect_teacher=request.args.get("teacher", type=int),
    )


@admin_bp.route("/admin/placements/create", methods=["POST"])
@login_required
@admin_required
def create_placement():
    student_id = request.form.get("student_id", type=int)
    teacher_id = request.form.get("teacher_id", type=int)
    notes = request.form.get("notes", "").strip()

    student_profile = StudentProfile.query.filter_by(user_id=student_id, status="approved").first()
    teacher_profile = TeacherProfile.query.filter_by(user_id=teacher_id, status="approved").first()
    if not student_profile or not teacher_profile:
        flash("Pick an approved student and an approved teacher.", "error")
        return redirect(url_for("admin.placements"))
    if not student_profile.class_id:
        flash(f"Set {student_profile.user.name}'s class first — lessons are timetabled per class.", "error")
        return redirect(url_for("admin.placements", class_id=-1))

    existing = StudentTeacherAssignment.query.filter_by(student_id=student_id, teacher_id=teacher_id).first()
    if existing:
        flash("That student is already placed with that teacher.", "info")
        return redirect(url_for("admin.placements"))

    db.session.add(StudentTeacherAssignment(
        student_id=student_id, teacher_id=teacher_id, assigned_by_id=current_user.id, notes=notes,
    ))
    db.session.flush()
    resync_rosters(teacher_id=teacher_id, class_id=student_profile.class_id)
    db.session.commit()
    flash(f"{student_profile.user.name} ({student_profile.class_label()}) placed with "
          f"{teacher_profile.user.name}.", "success")
    return redirect(url_for("admin.placements"))


@admin_bp.route("/admin/placements/class", methods=["POST"])
@login_required
@admin_required
def create_class_placement():
    """Place every enrolled student of one class with one teacher in one go."""
    class_id = request.form.get("class_id", type=int)
    teacher_id = request.form.get("teacher_id", type=int)
    cls = SchoolClass.query.get(class_id) if class_id else None
    teacher_profile = TeacherProfile.query.filter_by(user_id=teacher_id, status="approved").first()
    if not cls or not teacher_profile:
        flash("Pick a class and an approved teacher.", "error")
        return redirect(url_for("admin.placements"))

    already = {a.student_id for a in StudentTeacherAssignment.query.filter_by(teacher_id=teacher_id).all()}
    added = 0
    for sp in StudentProfile.query.filter_by(class_id=cls.id, status="approved").all():
        if sp.user_id in already or sp.user.is_banned:
            continue
        db.session.add(StudentTeacherAssignment(
            student_id=sp.user_id, teacher_id=teacher_id, assigned_by_id=current_user.id,
            notes=f"Placed with the whole {cls.name} class.",
        ))
        added += 1
    db.session.flush()
    resync_rosters(teacher_id=teacher_id, class_id=cls.id)
    db.session.commit()
    if added:
        flash(f"{added} {cls.name} student(s) placed with {teacher_profile.user.name}.", "success")
    else:
        flash(f"Nobody new to place: every {cls.name} student is already with "
              f"{teacher_profile.user.name}, or the class is empty.", "info")
    return redirect(url_for("admin.placements", class_id=cls.id))


@admin_bp.route("/admin/placements/<int:assignment_id>/remove", methods=["POST"])
@login_required
@admin_required
def remove_placement(assignment_id):
    assignment = StudentTeacherAssignment.query.get_or_404(assignment_id)
    teacher_id = assignment.teacher_id
    db.session.delete(assignment)
    db.session.flush()
    resync_rosters(teacher_id=teacher_id)
    db.session.commit()
    flash("Placement removed. They are off that teacher's upcoming lessons.", "info")
    return redirect(url_for("admin.placements"))


# ---------------------------------------------------------------------------
# User management / moderation
# ---------------------------------------------------------------------------

# Categories the All-users page can be filtered by. A person can belong to
# several at once (a teacher who is also a parent), so these are "has this
# role/relationship" tests, not mutually exclusive buckets.
USER_CATEGORIES = [
    ("all", "All"),
    ("teacher", "Teachers"),
    ("student", "Students"),
    ("parent", "Parents"),
    ("consultant", "Consultants"),
    ("staff", "Staff & admins"),
    ("guest", "Guests"),
]


def _category_conditions():
    """One SQL condition per category. "consultant" = someone who has asked
    for, or been invited to, a consultation. "guest" = a regular account that
    is none of the other things (e.g. someone invited to a one-off meeting)."""
    teacher = User.id.in_(db.session.query(TeacherProfile.user_id))
    student = User.id.in_(db.session.query(StudentProfile.user_id))
    parent = User.id.in_(
        db.session.query(ParentStudentLink.parent_id).filter(ParentStudentLink.status == "approved")
    )
    consultant = db.or_(
        User.id.in_(
            db.session.query(MeetingRequest.requester_id)
            .filter(MeetingRequest.kind.in_(["education", "business"]))
        ),
        User.id.in_(
            db.session.query(MeetingInvite.user_id)
            .join(Meeting, Meeting.id == MeetingInvite.meeting_id)
            .filter(Meeting.meeting_type == "consultation")
        ),
    )
    staff = User.role.in_(["admin", "registrar"])
    guest = db.and_(~teacher, ~student, ~parent, ~consultant, ~staff)
    return {
        "teacher": teacher, "student": student, "parent": parent,
        "consultant": consultant, "staff": staff, "guest": guest,
    }


@admin_bp.route("/admin/users")
@login_required
@admin_required
def users():
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "all")
    conds = _category_conditions()
    if category not in conds:
        category = "all"

    base = User.query
    if q:
        like = f"%{q}%"
        base = base.filter(db.or_(User.name.ilike(like), User.email.ilike(like)))

    # Count for each tab (respecting the search box), so the tabs show how
    # many people are behind them.
    counts = {"all": base.count()}
    for key, cond in conds.items():
        counts[key] = base.filter(cond).count()

    query = base.filter(conds[category]) if category != "all" else base
    all_users = query.order_by(User.created_at.desc()).limit(200).all()

    # Work out each listed user's categories for the little badges.
    ids = [u.id for u in all_users] or [0]
    tags = {u.id: [] for u in all_users}
    labels = {"teacher": "Teacher", "student": "Student", "parent": "Parent",
              "consultant": "Consultant"}
    for key, label in labels.items():
        for (uid,) in db.session.query(User.id).filter(User.id.in_(ids), conds[key]).all():
            tags[uid].append(label)
    for u in all_users:
        if u.is_admin:
            tags[u.id].insert(0, "Admin")
        elif u.is_registrar:
            tags[u.id].insert(0, "Registrar")
        if not tags[u.id]:
            tags[u.id].append("Guest")

    return render_template(
        "admin/users.html", users=all_users, q=q, category=category,
        categories=USER_CATEGORIES, counts=counts, tags=tags,
    )


@admin_bp.route("/admin/users/<int:user_id>")
@login_required
@admin_required
def user_detail(user_id):
    user = User.query.get_or_404(user_id)
    sessions_invited_count = MeetingInvite.query.filter_by(user_id=user.id).count()
    requests_made_count = MeetingRequest.query.filter_by(requester_id=user.id).count()
    return render_template(
        "admin/user_detail.html",
        user=user,
        sessions_invited_count=sessions_invited_count,
        requests_made_count=requests_made_count,
    )


@admin_bp.route("/admin/users/<int:user_id>/ban", methods=["POST"])
@login_required
@admin_required
def ban_user(user_id):
    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash("You can't ban your own account.", "error")
        return redirect(url_for("admin.user_detail", user_id=user_id))
    if user.is_admin:
        flash("Can't ban another admin from here — change their role first.", "error")
        return redirect(url_for("admin.user_detail", user_id=user_id))

    user.is_banned = True
    user.ban_reason = request.form.get("ban_reason", "").strip()
    user.banned_at = datetime.utcnow()
    db.session.flush()
    if user.student_profile and user.student_profile.class_id:
        resync_rosters(class_id=user.student_profile.class_id)   # drop them from class lessons
    db.session.commit()
    flash(f"{user.name}'s account has been banned.", "info")
    return redirect(url_for("admin.user_detail", user_id=user_id))


@admin_bp.route("/admin/users/<int:user_id>/unban", methods=["POST"])
@login_required
@admin_required
def unban_user(user_id):
    user = User.query.get_or_404(user_id)
    user.is_banned = False
    user.ban_reason = None
    user.banned_at = None
    db.session.flush()
    if user.student_profile and user.student_profile.class_id:
        resync_rosters(class_id=user.student_profile.class_id)
    db.session.commit()
    flash(f"{user.name}'s account has been reinstated.", "success")
    return redirect(url_for("admin.user_detail", user_id=user_id))


@admin_bp.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@login_required
@admin_required
def delete_user(user_id):
    """Permanently removes an account and the personal records tied to it.
    Sessions the person hosted are kept (history, attendance, recordings) and
    handed to the admin; upcoming ones are cancelled. Accounts with payment
    records can't be deleted — ban them instead, so the money trail stays."""
    from flask import current_app
    from models import ConsultationNote, ProgressReport, LessonPayment

    user = User.query.get_or_404(user_id)
    back = redirect(url_for("admin.user_detail", user_id=user_id))
    if user.id == current_user.id:
        flash("You can't delete your own account.", "error")
        return back
    if user.is_admin:
        flash("Can't delete another admin from here — change their role first.", "error")
        return back
    if (request.form.get("confirm_email") or "").strip().lower() != user.email.lower():
        flash("Type the account's email address exactly to confirm deletion.", "error")
        return back
    if LessonPayment.query.filter_by(user_id=user.id).count():
        flash(f"{user.name} has lesson payment records, so the account can't be deleted. "
              "Ban it instead to keep the payment history.", "error")
        return back

    name = user.name
    class_ids = set()

    # Verification documents: collect storage keys now, remove files after commit.
    doc_keys = []
    for prof in (user.student_profile, user.teacher_profile):
        if prof is not None:
            doc_keys += [d.stored_filename for d in prof.documents]
    if user.student_profile and user.student_profile.class_id:
        class_ids.add(user.student_profile.class_id)

    # Sessions they hosted: keep the record, cancel what hasn't happened, give to admin.
    for m in Meeting.query.filter_by(host_id=user.id).all():
        if m.status in ("scheduled", "live") and not m.ended_at:
            m.status = "cancelled"
        m.host_id = current_user.id

    # Records that belong to the person.
    MeetingInvite.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    MeetingParticipant.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    ConsultationNote.query.filter_by(author_id=user.id).delete(synchronize_session=False)
    MeetingRequest.query.filter_by(requester_id=user.id).delete(synchronize_session=False)
    ParentStudentLink.query.filter(
        (ParentStudentLink.parent_id == user.id) | (ParentStudentLink.student_id == user.id)
    ).delete(synchronize_session=False)
    StudentTeacherAssignment.query.filter(
        (StudentTeacherAssignment.student_id == user.id) | (StudentTeacherAssignment.teacher_id == user.id)
    ).delete(synchronize_session=False)
    ProgressReport.query.filter(
        (ProgressReport.student_id == user.id) | (ProgressReport.teacher_id == user.id)
    ).delete(synchronize_session=False)

    # Things they merely decided / reviewed / posted: keep, drop the pointer.
    MeetingRequest.query.filter_by(decided_by_id=user.id).update({"decided_by_id": None}, synchronize_session=False)
    Announcement.query.filter_by(created_by_id=user.id).update({"created_by_id": None}, synchronize_session=False)
    TeacherProfile.query.filter_by(reviewed_by_id=user.id).update({"reviewed_by_id": None}, synchronize_session=False)
    StudentProfile.query.filter_by(reviewed_by_id=user.id).update({"reviewed_by_id": None}, synchronize_session=False)

    db.session.flush()
    db.session.expire_all()
    user = db.session.get(User, user_id)
    db.session.delete(user)   # cascades to their teacher/student profile + documents
    db.session.flush()
    for cid in class_ids:
        resync_rosters(class_id=cid)
    db.session.commit()

    bucket = current_app.config["VERIFICATION_BUCKET"]
    for key in doc_keys:
        try:
            storage.delete_object(bucket, key)
        except Exception:  # noqa: BLE001 - the account is gone; a leftover file isn't worth failing for
            pass

    flash(f"{name}'s account has been deleted.", "success")
    return redirect(url_for("admin.users"))


@admin_bp.route("/admin/users/<int:user_id>/toggle-registrar", methods=["POST"])
@login_required
@admin_required
def toggle_registrar(user_id):
    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash("You can't change your own role from here.", "error")
        return redirect(url_for("admin.user_detail", user_id=user_id))
    if user.is_admin:
        flash("Can't demote an admin to registrar from here.", "error")
        return redirect(url_for("admin.user_detail", user_id=user_id))

    user.role = "client" if user.is_registrar else "registrar"
    db.session.commit()
    flash(f"{user.name} is now {'a registrar' if user.is_registrar else 'a regular user'}.", "success")
    return redirect(url_for("admin.user_detail", user_id=user_id))


# ---------------------------------------------------------------------------
# Admin-created accounts — the Director can enrol a teacher or student himself,
# even if they never signed up, then hand them their login details later.
# Accounts made here are approved straight away (the admin is vouching for
# them), so no document review is needed.
# ---------------------------------------------------------------------------

_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no look-alikes (0/O, 1/l/I)


def _generate_password(length=10):
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(length))


@admin_bp.route("/admin/users/new", methods=["GET", "POST"])
@login_required
@admin_required
def create_account():
    form = MultiDict()
    if request.method == "POST":
        form = request.form
        name = form.get("name", "").strip()
        email = form.get("email", "").strip().lower()
        account_type = form.get("account_type", "student")
        password = form.get("password", "").strip() or _generate_password()

        def fail(msg):
            flash(msg, "error")
            return render_template("admin/create_account.html", form=form, classes=active_classes(),
                                   stages=CAMBRIDGE_STAGES, programs=STUDENT_PROGRAMS)

        if account_type not in ("teacher", "student"):
            return fail("Choose whether this is a teacher or a student.")
        if not name or not email or "@" not in email:
            return fail("Enter a name and a valid email address.")
        if len(password) < 6:
            return fail("Password should be at least 6 characters.")
        if User.query.filter_by(email=email).first():
            return fail("An account with that email already exists.")

        user = User(name=name, email=email)
        user.set_password(password)
        db.session.add(user)
        db.session.flush()

        now = datetime.utcnow()
        if account_type == "teacher":
            valid_stage_keys = {k for k, _ in CAMBRIDGE_STAGES}
            stages = [x for x in form.getlist("stages") if x in valid_stage_keys]
            teacher_type = form.get("teacher_type", "official")
            if teacher_type not in ("official", "independent"):
                teacher_type = "official"
            db.session.add(TeacherProfile(
                user_id=user.id,
                headline=form.get("headline", "").strip() or None,
                subjects=form.get("subjects", "").strip() or None,
                stages=",".join(stages),
                teacher_type=teacher_type,
                status="approved", reviewed_at=now, reviewed_by_id=current_user.id,
            ))
        else:
            valid_programs = {k for k, _ in STUDENT_PROGRAMS}
            program = form.get("desired_stage")
            class_id = form.get("class_id", type=int)
            profile = StudentProfile(
                user_id=user.id,
                class_id=class_id if class_id and SchoolClass.query.get(class_id) else None,
                desired_stage=program if program in valid_programs else None,
                subjects_of_interest=form.get("subjects", "").strip() or None,
                notes="Account created by the administrator.",
                status="approved", reviewed_at=now, reviewed_by_id=current_user.id,
            )
            db.session.add(profile)
            db.session.flush()
            profile.ensure_reference()

        db.session.commit()
        return render_template(
            "admin/account_credentials.html", person=user, password=password,
            account_type=account_type, just_created=True,
            login_url=url_for("auth.login", _external=True),
        )

    return render_template("admin/create_account.html", form=form, classes=active_classes(),
                           stages=CAMBRIDGE_STAGES, programs=STUDENT_PROGRAMS)


@admin_bp.route("/admin/users/<int:user_id>/reset-password", methods=["POST"])
@login_required
@admin_required
def reset_password(user_id):
    """Set a fresh temporary password so the admin can (re)share login details."""
    user = User.query.get_or_404(user_id)
    if user.is_admin and user.id != current_user.id:
        flash("Can't reset another admin's password from here.", "error")
        return redirect(url_for("admin.user_detail", user_id=user.id))
    password = _generate_password()
    user.set_password(password)
    db.session.commit()
    return render_template(
        "admin/account_credentials.html", person=user, password=password,
        account_type=None, just_created=False,
        login_url=url_for("auth.login", _external=True),
    )
