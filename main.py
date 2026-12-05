import os
import threading
import tkinter as tk

import access_control
import coding_agent
import config
import dev_memory
import self_heal
import settings_store
from gui import VoiceAssistantGUI
from voice_assistant import VoiceAssistant


def main():
    """Initialize and wire settings, access control, coding bridge, dev memory, GUI, and assistant."""
    settings = settings_store.load_settings()
    access_control.set_access_mode(settings.get("MAVE_ACCESS_MODE", config.ACCESS_MODE))
    coding_agent.set_coding_effort(
        settings.get("MAVE_CODING_EFFORT", getattr(config, "CODING_EFFORT_LEVEL", "medium"))
    )

    initial_ui_mode = str(
        settings.get("MAVE_UI_MODE", getattr(config, "UI_MODE", "assistant")) or "assistant"
    ).strip().lower()
    if initial_ui_mode not in ("assistant", "developer"):
        initial_ui_mode = "assistant"

    root = tk.Tk()
    gui = VoiceAssistantGUI(root)
    assistant = VoiceAssistant(gui)

    access_control.set_permission_handler(gui.request_permission_prompt)
    coding_agent.set_transcript_callback(gui.add_transcript)

    def _current_active_project() -> str:
        stored = dev_memory.get_active_project()
        if stored:
            config.CODING_WORKSPACE_DIR = stored
            return stored
        return (
            settings.get("MAVE_WORKSPACE_DIR")
            or getattr(config, "CODING_WORKSPACE_DIR", "")
            or ""
        )

    def _refresh_dev_workspace(active_conv_id=None, render_active=False):
        projects = dev_memory.list_projects()
        active_proj = _current_active_project()
        conversations = dev_memory.list_conversations(project_dir=active_proj or None)

        resolved_cid = active_conv_id
        if resolved_cid is None:
            resolved_cid = dev_memory.get_active_conversation_id()

        active_conv = dev_memory.get_conversation(resolved_cid) if resolved_cid else None
        if active_conv is not None and active_proj:
            conv_proj = active_conv.get("project_dir") or ""
            norm_active = os.path.normcase(os.path.abspath(active_proj))
            if conv_proj:
                if os.path.normcase(os.path.abspath(conv_proj)) != norm_active:
                    active_conv = None
                    resolved_cid = None
            elif active_conv_id is None and conversations:
                active_conv = None
                resolved_cid = None

        if active_conv is None:
            if conversations:
                active_conv = conversations[0]
                resolved_cid = active_conv.get("id")
                if resolved_cid:
                    dev_memory.set_active_conversation_id(resolved_cid)
            else:
                resolved_cid = None
                if dev_memory.get_active_conversation_id() is not None:
                    dev_memory.set_active_conversation_id(None)

        gui.refresh_dev_sidebar(
            projects=projects,
            active_project=active_proj,
            conversations=conversations,
            active_conv_id=resolved_cid,
        )
        if render_active:
            gui.render_dev_conversation(active_conv)
        return active_conv

    def _on_options_save(updates):
        saved = settings_store.save_settings(updates)
        access_control.set_access_mode(
            saved.get("MAVE_ACCESS_MODE", config.ACCESS_MODE)
        )
        coding_agent.set_coding_effort(
            saved.get("MAVE_CODING_EFFORT", getattr(config, "CODING_EFFORT_LEVEL", "medium"))
        )
        assistant.reload_settings(saved)
        gui.update_settings_state(saved)

    def _on_mode_change(mode: str):
        norm = "developer" if str(mode or "").strip().lower() == "developer" else "assistant"
        settings_store.save_settings({"MAVE_UI_MODE": norm})
        assistant.set_operation_mode(norm)
        coding_agent.set_dev_mode_active(norm == "developer")
        if norm == "developer":
            _refresh_dev_workspace(render_active=True)

    def _on_dev_project_change(project_dir: str):
        if not project_dir:
            return
        norm_proj = dev_memory.set_active_project(project_dir)
        saved = settings_store.save_settings({"MAVE_WORKSPACE_DIR": norm_proj})
        gui.update_settings_state(saved)
        selected_conv = dev_memory.get_or_select_project_conversation(norm_proj)
        _refresh_dev_workspace(
            active_conv_id=selected_conv.get("id") if selected_conv else None,
            render_active=True,
        )

    def _on_dev_coding_model_change(model_name: str):
        cleaned = (model_name or "").strip()
        if not cleaned:
            return
        saved = settings_store.save_settings({"MAVE_CODING_MODEL": cleaned})
        if hasattr(assistant, "set_coding_model"):
            assistant.set_coding_model(saved.get("MAVE_CODING_MODEL", cleaned))
        gui.update_settings_state(saved)

    def _on_dev_effort_change(effort_level: str):
        norm_effort = coding_agent.set_coding_effort(effort_level)
        saved = settings_store.save_settings({"MAVE_CODING_EFFORT": norm_effort})
        if hasattr(assistant, "set_coding_effort"):
            assistant.set_coding_effort(norm_effort)
        gui.update_settings_state(saved)

    def _on_dev_permission_change(access_mode: str):
        norm_mode = access_control.set_access_mode(access_mode)
        saved = settings_store.save_settings({"MAVE_ACCESS_MODE": norm_mode})
        gui.update_settings_state(saved)

    def _on_dev_new_chat():
        active_proj = _current_active_project()
        conv = dev_memory.create_conversation(
            project_dir=active_proj or None,
            title="New Chat",
            set_active=True,
        )
        _refresh_dev_workspace(active_conv_id=conv.get("id"), render_active=True)

    def _on_dev_select_chat(conv_id: str):
        conv = dev_memory.get_conversation(conv_id)
        if conv is None:
            return
        dev_memory.set_active_conversation_id(conv_id)
        conv_proj = conv.get("project_dir") or ""
        if conv_proj:
            norm_proj = dev_memory.set_active_project(conv_proj)
            saved = settings_store.save_settings({"MAVE_WORKSPACE_DIR": norm_proj})
            gui.update_settings_state(saved)
        _refresh_dev_workspace(active_conv_id=conv_id, render_active=True)

    def _on_dev_delete_chat(conv_id: str):
        if not dev_memory.delete_conversation(conv_id):
            return
        _refresh_dev_workspace(render_active=True)

    def _on_dev_send(text: str):
        prompt = (text or "").strip()
        if not prompt:
            return
        active_cid = dev_memory.get_active_conversation_id()
        active_proj = _current_active_project()
        if active_cid and active_proj:
            existing_conv = dev_memory.get_conversation(active_cid)
            if existing_conv is None:
                active_cid = None
            else:
                conv_proj = existing_conv.get("project_dir") or ""
                if conv_proj and (
                    os.path.normcase(os.path.abspath(conv_proj))
                    != os.path.normcase(os.path.abspath(active_proj))
                ):
                    active_cid = None
        model_name = getattr(
            config, "GEMINI_CODING_MODEL", coding_agent.DEFAULT_CODING_MODEL
        )
        effort = coding_agent.get_coding_effort()

        gui.append_dev_message("user", prompt)
        gui.set_dev_busy(True, f"Thinking ({effort.title()})...")

        def _on_status(status_text: str):
            if status_text:
                gui.set_dev_busy(True, status_text)

        def _worker():
            try:
                result = coding_agent.run_dev_chat_turn(
                    task=prompt,
                    conversation_id=active_cid,
                    project_dir=active_proj or None,
                    model_name=model_name,
                    effort_level=effort,
                    on_status=_on_status,
                )
                reply = result.get("assistant_text") or result.get("error") or ""
                if reply:
                    gui.append_dev_message(
                        "assistant",
                        reply,
                        model=result.get("model"),
                        effort=result.get("effort"),
                        modified_files=result.get("modified_files"),
                    )
                _refresh_dev_workspace(
                    active_conv_id=result.get("conversation_id"),
                    render_active=False,
                )
            except Exception as exc:
                gui.append_dev_message("system", f"Developer turn failed: {exc}")
            finally:
                gui.set_dev_busy(False, "Ready")

        threading.Thread(target=_worker, daemon=True).start()

    def _on_dev_chat_event(event: dict):
        if not isinstance(event, dict):
            return
        etype = event.get("type")
        if etype == "status":
            status_text = str(event.get("status") or "").strip()
            gui.set_dev_busy(bool(status_text), status_text or "Ready")
        elif etype == "turn_complete":
            if event.get("source") == "voice":
                user_txt = (event.get("user_text") or "").strip()
                if user_txt:
                    gui.append_dev_message("user", user_txt)
                reply = event.get("assistant_text") or event.get("error") or ""
                if reply:
                    gui.append_dev_message(
                        "assistant",
                        reply,
                        model=event.get("model"),
                        effort=event.get("effort"),
                        modified_files=event.get("modified_files"),
                    )
            _refresh_dev_workspace(
                active_conv_id=event.get("conversation_id"),
                render_active=False,
            )
            gui.set_dev_busy(False, "Ready")
        elif etype == "voice_transcript":
            if event.get("logged_by_coding_tool"):
                return
            user_txt = (event.get("user_text") or "").strip()
            ai_txt = (event.get("assistant_text") or "").strip()
            if user_txt:
                gui.append_dev_message("user", user_txt)
            if ai_txt:
                if event.get("interrupted") and "[interrupted]" not in ai_txt:
                    ai_txt = f"{ai_txt} [interrupted]"
                gui.append_dev_message("assistant", ai_txt, model="Voice Live")
            _refresh_dev_workspace(
                active_conv_id=event.get("conversation_id"),
                render_active=False,
            )

    coding_agent.set_dev_chat_callback(_on_dev_chat_event)

    def _on_self_heal_status(status_text: str):
        clean = str(status_text or "").strip()
        if clean:
            gui.update_status(f"⏳ {clean}")
            gui.set_dev_busy(True, clean)
        else:
            gui.set_dev_busy(False, "Ready")
            idle_fn = getattr(assistant, "_idle_status", None)
            if callable(idle_fn):
                try:
                    gui.update_status(idle_fn())
                    return
                except Exception:
                    pass
            gui.update_status("🎤 Listening")

    def _on_self_heal_restart():
        gui.schedule_restart(main_script_path=os.path.abspath(__file__), delay_ms=1000)

    self_heal.set_status_callback(_on_self_heal_status)
    self_heal.set_restart_callback(_on_self_heal_restart)

    # Assistant Mode bindings
    gui.bind_mic_toggle(assistant.toggle_mic)
    gui.bind_send_text(assistant.send_text_message)
    gui.bind_voice_change(assistant.set_voice)
    gui.bind_device_change(assistant.set_input_device)
    gui.bind_ptt_mode(assistant.set_ptt_mode)
    gui.bind_ptt_active(assistant.set_ptt_active)
    gui.bind_device_refresh(assistant.list_input_devices)
    gui.bind_audio_level_provider(assistant.get_audio_levels)
    gui.bind_settings_snapshot(assistant.get_settings_snapshot)
    gui.bind_options_save(_on_options_save)
    gui.bind_shutdown(assistant.shutdown)

    # Developer Mode bindings
    gui.bind_mode_change(_on_mode_change)
    gui.bind_dev_send(_on_dev_send)
    gui.bind_dev_new_chat(_on_dev_new_chat)
    gui.bind_dev_select_chat(_on_dev_select_chat)
    gui.bind_dev_delete_chat(_on_dev_delete_chat)
    gui.bind_dev_project_change(_on_dev_project_change)
    gui.bind_dev_coding_model_change(_on_dev_coding_model_change)
    gui.bind_dev_effort_change(_on_dev_effort_change)
    gui.bind_dev_permission_change(_on_dev_permission_change)

    gui.set_input_devices(assistant.list_input_devices())
    gui.update_settings_state(settings)

    assistant.set_operation_mode(initial_ui_mode)
    coding_agent.set_dev_mode_active(initial_ui_mode == "developer")
    _refresh_dev_workspace(render_active=True)
    if initial_ui_mode == "developer":
        gui.set_mode("developer")

    if not settings.get("GEMINI_API_KEY"):
        root.after(150, lambda: gui.open_options(initial_tab="api"))

    assistant.start()
    root.mainloop()


if __name__ == "__main__":
    main()
