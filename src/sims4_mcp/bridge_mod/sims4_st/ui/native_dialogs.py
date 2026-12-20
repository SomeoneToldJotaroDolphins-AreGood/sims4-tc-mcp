# -*- coding: utf-8 -*-
"""Patch-resilient native TS4 UI dialog implementation (Phase 1)."""

from ..config import log_exception
from .base import RoleplayUI

RESPONSE_REPLY = 1001
RESPONSE_NEXT_PAGE = 1002
RESPONSE_CONTINUE = 1003
RESPONSE_END_SCENE = 1004


def escape_scaleform_text(text):
    """Escape characters that break TS4 Scaleform HTML text widgets (idempotent)."""
    s = str(text or "")
    s = s.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def paginate_text(text, max_chars=420):
    """Split long replies cleanly on sentence/word boundaries."""
    cleaned = " ".join(str(text or "").strip().split())
    if not cleaned:
        return [""]
    if max_chars <= 0 or len(cleaned) <= max_chars:
        return [cleaned]
    pages = []
    remaining = cleaned
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        split_at = -1
        for punct in (". ", "! ", "? ", "; ", "\n"):
            idx = window.rfind(punct)
            if idx >= max_chars // 3:
                split_at = max(split_at, idx + 1)
        if split_at == -1:
            idx = window.rfind(" ")
            split_at = idx if idx >= max_chars // 3 else max_chars
        pages.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        pages.append(remaining)
    return pages


def _raw_loc(text):
    from sims4.localization import LocalizationHelperTuning
    return LocalizationHelperTuning.get_raw_text(escape_scaleform_text(text))


def _sim_info(sim_id):
    if not sim_id:
        return None
    import services
    return services.sim_info_manager().get(int(sim_id))


def _sim_icon(sim_info):
    if sim_info is None:
        return None
    try:
        from distributor.shared_messages import IconInfoData
        return IconInfoData(obj_instance=sim_info)
    except Exception:
        return None


def _sim_resolver(sim_info):
    if sim_info is None:
        return None
    try:
        from event_testing.resolver import SingleSimResolver
        return SingleSimResolver(sim_info)
    except Exception:
        return None


def _build_dialog(factory_cls, owner_info, resolver_info=None, icon_info=None, **kwargs):
    factory = factory_cls.TunableFactory()
    resolver = _sim_resolver(resolver_info or owner_info)
    if resolver is not None:
        kwargs["resolver"] = resolver
    icon_data = _sim_icon(icon_info or owner_info)
    if icon_data is not None:
        kwargs["icon"] = lambda *args, **kw: icon_data
    return factory.default(owner_info, **kwargs), icon_data


def _show_with_icon(dialog, icon_data):
    if icon_data is not None:
        try:
            dialog.show_dialog(icon_override=icon_data)
            return
        except TypeError:
            pass
    dialog.show_dialog()


def _build_text_input(max_length=400):
    from ui.ui_text_input import UiTextInput
    initial_fn = lambda *args, **kwargs: _raw_loc("")
    try:
        from ui.ui_text_input import _TextInputLengthFixed
        length_restriction = _TextInputLengthFixed(min_length=None, max_length=int(max_length))
        return UiTextInput(
            sort_order=0,
            default_text=None,
            initial_value=initial_fn,
            title=None,
            length_restriction=length_restriction,
            restricted_characters=None,
            check_profanity=False,
            height=None,
        )
    except Exception:
        text_input = UiTextInput(sort_order=0)
        text_input.max_length = int(max_length)
        text_input.initial_value = initial_fn
        return text_input


class _TextInputMap(dict):
    """Dict mapping exposing keys as attributes for TS4 UiDialogTextInput.on_text_input."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


def _wrap_text_inputs(text_input):
    mapping = {"text_input": text_input}
    try:
        from sims4.collections import make_immutable_slots_class
        slots_cls = make_immutable_slots_class(("text_input",))
        wrapped = slots_cls(mapping)
        if (
            getattr(wrapped, "text_input", None) is text_input
            and dict(wrapped.items()).get("text_input") is text_input
        ):
            return wrapped
    except Exception:
        pass
    return _TextInputMap(mapping)


class NativeRoleplayUI(RoleplayUI):
    """Renders Sims 4-ST conversations via native Python UiDialog classes."""

    def __init__(self, ui_mode="notification"):
        super(NativeRoleplayUI, self).__init__(ui_mode=ui_mode)
        self._saved_clock_speed = None

    def _capture_clock_speed(self):
        try:
            import services
            clk = services.game_clock_service()
            self._saved_clock_speed = clk.clock_speed
        except Exception:
            self._saved_clock_speed = None

    def _restore_clock_speed(self):
        if self._saved_clock_speed is None:
            return
        try:
            import services
            from clock import ClockSpeedMode
            clk = services.game_clock_service()
            if clk.clock_speed == ClockSpeedMode.PAUSED and self._saved_clock_speed != ClockSpeedMode.PAUSED:
                clk.set_clock_speed(self._saved_clock_speed)
        except Exception:
            pass
        finally:
            self._saved_clock_speed = None

    def open_input_dialog(self, actor_sim_id, target_sim_id, target_name, on_submit):
        import services
        from ui.ui_dialog_generic import UiDialogTextInputOkCancel

        actor_info = _sim_info(actor_sim_id) or services.active_sim_info()
        target_info = _sim_info(target_sim_id)
        self._capture_clock_speed()

        text_input = _build_text_input(max_length=400)
        dialog, icon_data = _build_dialog(
            UiDialogTextInputOkCancel,
            actor_info,
            icon_info=target_info or actor_info,
            text=lambda *args, **kwargs: _raw_loc("Type dialogue and *inline actions* (e.g. \"Hi!\" *smiles*)"),
            title=lambda *args, **kwargs: _raw_loc("Speak to {}".format(target_name or "Sim")),
            text_inputs=_wrap_text_inputs(text_input),
        )

        def _on_response(dlg):
            self._restore_clock_speed()
            if getattr(dlg, "accepted", False):
                responses = getattr(dlg, "text_input_responses", None) or {}
                raw = str(responses.get("text_input") or "").strip()
                if not raw and responses:
                    raw = str(next(iter(responses.values()), "") or "").strip()
                if raw and on_submit is not None:
                    on_submit(raw)

        dialog.add_listener(_on_response)
        _show_with_icon(dialog, icon_data)

    def _schedule_or_run(self, delay_ms, fn):
        ms = int(delay_ms or 0)
        if ms <= 0:
            fn()
            return
        try:
            import alarms
            import clock
            import services
            owner = services.current_zone()
            alarms.add_alarm_real_time(
                owner,
                clock.interval_in_real_seconds(ms / 1000.0),
                lambda _h: fn(),
            )
        except Exception:
            fn()

    def show_reply(self, payload, on_reply, on_continue=None, on_end=None):
        mode = payload.get("ui_mode") or self.ui_mode
        delay_ms = int(payload.get("delay_ms") or 0)
        pages = list(payload.get("pages") or [])
        if not pages:
            pages = paginate_text(payload.get("text") or "")

        def _display_page(page_idx):
            if mode == "modal":
                self._show_modal_page(payload, pages, page_idx, on_reply, on_continue, on_end, _display_page)
            else:
                self._show_notification_page(payload, pages, page_idx, on_reply, on_continue, _display_page)

        self._schedule_or_run(delay_ms, lambda: _display_page(0))

    def _show_notification_page(self, payload, pages, page_idx, on_reply, on_continue, show_page_fn):
        import services
        from ui.ui_dialog import UiDialogResponse
        from ui.ui_dialog_notification import UiDialogNotification

        speaker_name = str(payload.get("speaker_name") or "Character")
        speaker_info = _sim_info(payload.get("speaker_sim_id")) or services.active_sim_info()
        title_str = speaker_name
        if len(pages) > 1:
            title_str = "{} ({}/{})".format(speaker_name, page_idx + 1, len(pages))

        responses = []
        if page_idx + 1 < len(pages):
            responses.append(
                UiDialogResponse(
                    dialog_response_id=RESPONSE_NEXT_PAGE,
                    text=lambda *args, **kwargs: _raw_loc("Next Page"),
                )
            )
        responses.append(
            UiDialogResponse(
                dialog_response_id=RESPONSE_REPLY,
                text=lambda *args, **kwargs: _raw_loc("Reply"),
            )
        )
        responses.append(
            UiDialogResponse(
                dialog_response_id=RESPONSE_CONTINUE,
                text=lambda *args, **kwargs: _raw_loc("Continue"),
            )
        )

        notif, icon_data = _build_dialog(
            UiDialogNotification,
            speaker_info,
            title=lambda *args, **kwargs: _raw_loc(title_str),
            text=lambda *args, **kwargs: _raw_loc(pages[page_idx]),
            ui_responses=tuple(responses),
        )

        def _on_response(dlg):
            rid = getattr(dlg, "response", None)
            if rid == RESPONSE_NEXT_PAGE and page_idx + 1 < len(pages):
                show_page_fn(page_idx + 1)
            elif rid == RESPONSE_REPLY and on_reply is not None:
                on_reply()
            elif rid == RESPONSE_CONTINUE and on_continue is not None:
                on_continue()

        notif.add_listener(_on_response)
        _show_with_icon(notif, icon_data)

    def _show_modal_page(self, payload, pages, page_idx, on_reply, on_continue, on_end, show_page_fn):
        import services
        from ui.ui_dialog import UiDialog, UiDialogResponse

        speaker_name = str(payload.get("speaker_name") or "Character")
        speaker_info = _sim_info(payload.get("speaker_sim_id")) or services.active_sim_info()
        body = "\n\n".join(pages) if page_idx == 0 else pages[page_idx]

        responses = [
            UiDialogResponse(
                dialog_response_id=RESPONSE_REPLY,
                text=lambda *args, **kwargs: _raw_loc("Reply"),
            ),
            UiDialogResponse(
                dialog_response_id=RESPONSE_CONTINUE,
                text=lambda *args, **kwargs: _raw_loc("Continue"),
            ),
            UiDialogResponse(
                dialog_response_id=RESPONSE_END_SCENE,
                text=lambda *args, **kwargs: _raw_loc("End Scene"),
            ),
        ]

        dlg, icon_data = _build_dialog(
            UiDialog,
            speaker_info,
            title=lambda *args, **kwargs: _raw_loc(speaker_name),
            text=lambda *args, **kwargs: _raw_loc(body),
            ui_responses=tuple(responses),
        )

        def _on_response(dialog):
            rid = getattr(dialog, "response", None)
            if rid == RESPONSE_REPLY and on_reply is not None:
                on_reply()
            elif rid == RESPONSE_CONTINUE and on_continue is not None:
                on_continue()
            elif rid == RESPONSE_END_SCENE and on_end is not None:
                on_end()

        dlg.add_listener(_on_response)
        _show_with_icon(dlg, icon_data)

    def show_thinking(self, speaker_name):
        self.show_notification("Sims 4-ST", "{} is listening...".format(speaker_name or "Character"))

    def show_notification(self, title, text):
        try:
            import services
            from ui.ui_dialog_notification import UiDialogNotification
            owner = services.active_sim_info()
            notif, icon_data = _build_dialog(
                UiDialogNotification,
                owner,
                title=lambda *args, **kwargs: _raw_loc(title),
                text=lambda *args, **kwargs: _raw_loc(text),
            )
            _show_with_icon(notif, icon_data)
        except Exception as exc:
            log_exception("show_notification failed", exc)

    def show_error(self, error_text):
        self.show_notification("Sims 4-ST Error", str(error_text or "Unknown error"))

    def show_picker(self, title, rows, on_select):
        import services
        from ui.ui_dialog_picker import ObjectPickerRow, UiObjectPicker

        owner = services.active_sim_info()
        picker_rows = []
        for idx, item in enumerate(rows or []):
            name = str(item.get("name") or item.get("id") or idx)
            desc = str(item.get("description") or "")
            tag = item.get("tag", item.get("id", name))
            picker_rows.append(
                ObjectPickerRow(
                    option_id=idx,
                    name=_raw_loc(name),
                    row_description=_raw_loc(desc),
                    tag=tag,
                )
            )

        factory = UiObjectPicker.TunableFactory()
        picker = factory.default(
            owner,
            title=lambda *args, **kwargs: _raw_loc(title),
            min_selectable=1,
            max_selectable=1,
        )
        for row in picker_rows:
            picker.add_row(row)

        def _on_picked(dlg):
            if getattr(dlg, "accepted", False):
                chosen = list(getattr(dlg, "get_result_tags", lambda: ())())
                if chosen and on_select is not None:
                    on_select(chosen[0])

        picker.add_listener(_on_picked)
        picker.show_dialog()
