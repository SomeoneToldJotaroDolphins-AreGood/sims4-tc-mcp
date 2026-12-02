# -*- coding: utf-8 -*-
"""Abstract UI interface so a Scaleform HUD overlay can replace native dialogs later."""


class RoleplayUI(object):
    """Contract between BridgeRuntime and the in-game UI renderer."""

    def __init__(self, ui_mode="notification"):
        self.ui_mode = ui_mode if ui_mode in ("hud", "notification", "modal") else "notification"

    def set_ui_mode(self, ui_mode):
        if ui_mode in ("hud", "notification", "modal"):
            self.ui_mode = ui_mode
        return self.ui_mode

    def open_input_dialog(self, actor_sim_id, target_sim_id, target_name, on_submit):
        raise NotImplementedError

    def show_reply(self, payload, on_reply, on_continue=None, on_end=None):
        raise NotImplementedError

    def show_thinking(self, speaker_name):
        raise NotImplementedError

    def show_notification(self, title, text):
        raise NotImplementedError

    def show_error(self, error_text):
        raise NotImplementedError

    def show_picker(self, title, rows, on_select):
        raise NotImplementedError
