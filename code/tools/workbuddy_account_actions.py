"""Local-only WorkBuddy account administration. Never modifies a task binding."""
from dataclasses import replace
import json
import os
from pathlib import Path
import re
from threading import Thread
from uuid import uuid4

from native_harness_api.errors import ChannelError
from public_harness_auth_status import logout_account
from public_harness_login import RETAINED, supervise
from public_harness_login_profile import create_profile
from public_harness_runtime_assets import verify_node_runtime_assets, workbuddy_command


def login_profile(target, parent, ui):
    assets = verify_node_runtime_assets(target.assets_root, adapter_id=target.recipe['adapter_id'])
    command = workbuddy_command(assets, named_pipe=False)
    if ui.cancel_requested:
        return None
    parent.mkdir(exist_ok=True)
    profile = create_profile(parent)
    result = supervise(assets, profile, ui, command=command)
    return profile.root.name if result['success'] else None


class LoginInteraction:
    """In-process adapter for the original supervisor's local-user confirmations."""
    def __init__(self, lock, operation):
        self.lock, self.operation = lock, operation
        self.answer = None
        self.cancel_requested = False
        self.identity = None

    def begin(self, action, event=None):
        with self.lock:
            self.answer = None
            if action == 'confirm_account_identity':
                account = event['account']
                # Only public identity, never the handoff URL or native auth payload.
                name = account.get('displayName') or account['id']
                name = ''.join(c for c in name[:100] if c.isprintable())
                self.identity = (event['digest'], name)
            self.operation.update(stage=action, prompt=uuid4().hex)
            if self.identity and action == 'confirm_account_identity':
                self.operation['account'] = self.identity[1]

    def abandon(self):
        with self.lock:
            self.answer = None
            self.operation.pop('prompt', None)
            self.operation.pop('account', None)
            self.operation['stage'] = 'waiting'

    def poll(self):
        with self.lock:
            result, self.answer = self.answer, None
            return result


class WorkBuddyAccountActions:
    def __init__(self, console, config_path, *, login=login_profile, logout=logout_account):
        self.console, self.login, self.logout = console, login, logout
        self.bound = console.target
        self.config_path = Path(config_path)
        self.directory = self.config_path.parent / 'workbuddy-desktop-profiles'
        self.index = self.config_path.parent / 'workbuddy-desktop-accounts.json'
        self.profiles, self.selected = {}, 'bound'
        self.operation = self.interaction = self.thread = None
        if not self.bound:
            return
        if self.index.exists():
            data = json.loads(self.index.read_text(encoding='utf-8'))
            self.profiles, self.selected = data['profiles'], data['selected']
            if self.selected != 'bound':
                console.target = self.target(self.selected)

    def target(self, profile_id):
        if profile_id == 'bound':
            return self.bound
        if not isinstance(profile_id, str) or not re.fullmatch(r'workbuddy-managed-[0-9a-f]{32}', profile_id):
            raise ChannelError('WORKBUDDY_PROFILE_NOT_FOUND', 404)
        value = self.profiles.get(profile_id)
        if value is None:
            raise ChannelError('WORKBUDDY_PROFILE_NOT_FOUND', 404)
        return replace(self.bound, recipe={**self.bound.recipe,
            'profile_path': str(self.directory / profile_id), 'profile_id': profile_id,
            'account_fingerprint': value['fingerprint']})

    def available(self):
        controller = self.console.controller
        return (self.bound is not None and not self.console.runner_attached
                and controller.state == 'offline' and getattr(controller, 'local_intent', {}).get('paused') is True
                and not controller.fatal_cleanup and not self.console.cleanup_uncertain
                and not self.console.stopping.is_set())

    def view(self):
        if self.bound is None:
            return {}
        return {'account_controls': True, 'account_actions_available': self.available(),
                'selected_profile': self.selected, 'node_profile_selected': self.selected == 'bound',
                'profiles': [{'id': 'bound', 'name': '节点绑定的账号'}] +
                    [{'id': key, 'name': value['name']} for key, value in self.profiles.items()],
                'account_operation': dict(self.operation) if self.operation else None}

    def action(self, body):
        if type(body) is not dict:
            raise ChannelError('WORKBUDDY_ACTION_INVALID', 400)
        action = body.get('action')
        if action in ('confirm', 'cancel'):
            current = self.operation
            if not self.thread or not self.interaction or body.get('id') != current['id']:
                raise ChannelError('WORKBUDDY_ACTION_STALE', 409)
            if action == 'cancel':
                self.interaction.cancel_requested = True
            else:
                if not current.get('prompt') or body.get('prompt') != current['prompt'] or type(body.get('approve')) is not bool:
                    raise ChannelError('WORKBUDDY_CONFIRMATION_STALE', 409)
                current.pop('prompt')
                self.interaction.answer = body['approve']
            return self.view()
        if not self.available() or self.thread:
            raise ChannelError('WORKBUDDY_ACCOUNT_BUSY', 409)
        if action not in ('login', 'logout', 'switch'):
            raise ChannelError('WORKBUDDY_ACTION_INVALID', 400)
        profile_id = body.get('profile') if action == 'switch' else self.selected
        if action == 'logout' and profile_id == 'bound' and self.console.controller.journal_summary()[0]:
            raise ChannelError('WORKBUDDY_TASK_RECOVERY_PENDING', 409)
        target = self.target(profile_id)
        self.operation = {'id': uuid4().hex, 'action': action, 'stage': 'preparing'}
        self.interaction = LoginInteraction(self.console.lock, self.operation) if action == 'login' else None
        self.console._cancel_profile_probe()
        self.thread = Thread(target=self._run, args=(action, profile_id, target), name='workbuddy-account-action')
        self.thread.start()
        return self.view()

    def _save_selection(self, profile_id, profiles):
        temporary = self.index.with_name(self.index.name + '.' + uuid4().hex)
        try:
            with temporary.open('x', encoding='utf-8') as stream:
                json.dump({'profiles': profiles, 'selected': profile_id}, stream, ensure_ascii=False)
            os.replace(temporary, self.index)
        finally:
            temporary.unlink(missing_ok=True)
        self.profiles, self.selected = profiles, profile_id
        self.console.target = self.target(profile_id)

    def _run(self, action, profile_id, target):
        console = self.console
        stage = 'failed'
        try:
            with console.profile_gate:
                with console.lock:
                    permitted = self.available()
                if not permitted:
                    return
                if action == 'login':
                    account = self.login(target, self.directory, self.interaction)
                    if account and self.interaction.identity and not self.interaction.cancel_requested:
                        fingerprint, name = self.interaction.identity
                        with console.lock:
                            self._save_selection(account, {**self.profiles, account: {'fingerprint': fingerprint, 'name': name}})
                        stage = 'done'
                    elif self.interaction.cancel_requested:
                        stage = 'cancelled'
                elif action == 'logout':
                    if profile_id == 'bound' and console.controller.journal_summary()[0]:
                        return
                    status = self.logout(target)
                    if status['status'] == 'signed_out':
                        stage = 'done'
                else:
                    status = console.read_profile(target, None)
                    if status['status'] in ('signed_in', 'signed_out'):
                        with console.lock:
                            self._save_selection(profile_id, self.profiles)
                        stage = 'done'
        except Exception:
            stage = 'failed'
        finally:
            with console.lock:
                if RETAINED or console.retained_probe():
                    console.cleanup_uncertain = True
                    stage = 'cleanup_uncertain'
                console.source, console.observation, console.last_verified = None, None, None
                console.next_read = 0
                self.operation.update(stage=stage)
                self.operation.pop('prompt', None)
                self.operation.pop('account', None)
                self.thread = self.interaction = None
