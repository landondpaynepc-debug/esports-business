import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import EsportsBot, is_staff, load_config, ticket_overwrites
from moderation import target_error
from panels import panel, TicketControls, TicketForm
from storage import Store
from transcripts import export_transcript, render_message
from welcome import WELCOME_MESSAGES, choose_greeting, welcome_panel
from verification import unverified_role, verification_panel


class StoreTests(unittest.TestCase):
    def test_verification_role_requires_permission_and_hierarchy(self):
        role = MagicMock(spec=discord.Role)
        role.managed = False
        role.__ge__.return_value = False
        guild = NS(get_role=Mock(return_value=role), default_role=discord.Object(1),
                   me=NS(top_role=discord.Object(99), guild_permissions=NS(manage_roles=True)))
        self.assertIs(unverified_role(guild, load_config()), role)
        role.__ge__.return_value = True
        with self.assertRaisesRegex(ValueError, 'above'):
            unverified_role(guild, load_config())
        role.__ge__.return_value = False
        guild.me.guild_permissions.manage_roles = False
        with self.assertRaisesRegex(ValueError, 'Manage Roles'):
            unverified_role(guild, load_config())

    def test_duplicate_tickets_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.db'
            store = Store(path)
            store.add_ticket(101, 1, 'general')
            with self.assertRaises(sqlite3.IntegrityError):
                store.add_ticket(102, 1, 'general')
            store.add_ticket(103, 1, 'paid')
            store.execute('UPDATE tickets SET claimed_by=5 WHERE channel_id=101')
            store.close()
            store = Store(path)
            self.assertEqual(store.ticket(101)['claimed_by'], 5)
            store.execute("UPDATE tickets SET status='closed' WHERE channel_id=101")
            store.add_ticket(104, 1, 'general')
            self.assertEqual(store.active(1, 'general')['channel_id'], 104)
            store.close()

    def test_moderator_hierarchy(self):
        guild = NS(owner_id=1, me=NS(id=9, top_role=80))
        actor = NS(id=2, top_role=50)
        self.assertIsNone(target_error(guild, actor, NS(id=3, top_role=20)))
        for target in (NS(id=1, top_role=100), NS(id=2, top_role=50), NS(id=3, top_role=50), NS(id=9, top_role=80)):
            self.assertIsNotNone(target_error(guild, actor, target))
        self.assertIsNotNone(target_error(guild, NS(id=1, top_role=100), NS(id=3, top_role=90)))

    def test_staff_is_scoped_by_ticket_kind(self):
        cfg = load_config()
        cfg['tickets']['ownership']['staff_role_ids'] = ['7']
        member = NS(guild_permissions=NS(administrator=False), roles=[NS(id=1564325589827977330)])
        self.assertTrue(is_staff(member, 'general', cfg))
        self.assertFalse(is_staff(member, 'ownership', cfg))
        member.guild_permissions.administrator = True
        self.assertTrue(is_staff(member, 'ownership', cfg))

    def test_ownership_role_excludes_general_staff(self):
        cfg = load_config()
        staff = NS(guild_permissions=NS(administrator=False), roles=[NS(id=1564325589827977330)])
        owner_staff = NS(guild_permissions=NS(administrator=False), roles=[NS(id=1569413223558680686)])
        self.assertFalse(is_staff(staff, 'ownership', cfg))
        self.assertTrue(is_staff(owner_staff, 'ownership', cfg))
        self.assertTrue(is_staff(staff, 'general', cfg))
        self.assertTrue(is_staff(staff, 'paid', cfg))

    def test_ticket_overwrites_are_private(self):
        guild = NS(default_role=discord.Object(1), me=discord.Object(2))
        owner, staff = discord.Object(3), discord.Object(4)
        permissions = ticket_overwrites(guild, owner, [staff])
        self.assertFalse(permissions[guild.default_role].view_channel)
        self.assertTrue(permissions[owner].view_channel)
        self.assertTrue(permissions[staff].send_messages)
        self.assertFalse(permissions[owner].create_public_threads)
        self.assertTrue(permissions[guild.me].mention_everyone)
        self.assertIsNone(permissions[owner].mention_everyone)
        self.assertIsNone(permissions[staff].mention_everyone)
        self.assertEqual(len(permissions), 4)
        with self.assertRaises(ValueError):
            ticket_overwrites(guild, owner, [guild.default_role])

    def test_transcript_escapes_untrusted_content(self):
        msg = NS(content='<script>alert(1)</script>', author=NS(id=1), id=5,
                 created_at=datetime.now(timezone.utc), edited_at=None, embeds=[],
                 attachments=[NS(url='javascript:alert(1)', filename='<evil>')])
        rendered = render_message(msg)
        self.assertNotIn('<script>', rendered)
        self.assertNotIn('href="javascript:', rendered)
        self.assertIn('&lt;evil&gt;', rendered)


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bot = EsportsBot(load_config(), Path(self.tmp.name) / 'state.db')
        self.bot._connection.user = NS(id=99, name=self.bot.config['name'])
        self.bot.ready_for_tickets = True
        self.bot.refresh_existing_panels = AsyncMock()

    async def asyncTearDown(self):
        await self.bot.close()
        self.tmp.cleanup()

    def interaction(self):
        return NS(channel_id=100, id=987654, user=NS(id=5), message=None,
                  response=NS(defer=AsyncMock(), is_done=lambda: True),
                  followup=NS(send=AsyncMock()))

    async def test_status_refreshes_server_count_in_watching_activity(self):
        self.bot.is_ready = Mock(return_value=True)
        self.bot.fetch_guild = AsyncMock(side_effect=[NS(approximate_member_count=1234), NS(approximate_member_count=1235)])
        self.bot.change_presence = AsyncMock()
        await self.bot.member_count_status()
        await self.bot.member_count_status()
        activities = [call.kwargs['activity'] for call in self.bot.change_presence.await_args_list]
        self.assertEqual([activity.name for activity in activities], ['1,234 members!', '1,235 members!'])
        self.assertTrue(all(activity.type == discord.ActivityType.watching for activity in activities))
        self.bot.fetch_guild.assert_awaited_with(int(self.bot.config['guild_id']), with_counts=True)
        self.assertEqual(self.bot.member_count_status.minutes, 1)

    async def test_status_recovers_after_temporary_failure(self):
        self.bot.is_ready = Mock(return_value=True)
        self.bot.fetch_guild = AsyncMock(side_effect=[OSError('Temporary network failure'), NS(approximate_member_count=42)])
        self.bot.change_presence = AsyncMock()
        with self.assertLogs('esports', level='WARNING'):
            await self.bot.member_count_status()
        self.bot.change_presence.assert_not_awaited()
        await self.bot.member_count_status()
        self.assertEqual(self.bot.change_presence.await_args.kwargs['activity'].name, '42 members!')

    async def test_all_panels_serialize_and_buttons_persist(self):
        ids = []
        for kind in ('dashboard', 'marketplace', 'support', 'rules'):
            view = panel(self.bot, kind)
            payload = json.dumps(view.to_components())
            self.assertIn(self.bot.config['branding']['banner_url'], payload)
            self.assertNotIn('attachment://footer.png', payload)
            self.assertEqual(sum(isinstance(item, discord.ui.MediaGallery) for item in view.walk_children()), 1)
            self.assertLessEqual(view.content_length(), 4000)
            self.assertLessEqual(view.total_children_count, 40)
            self.assertTrue(view.is_persistent())
            for item in view.walk_children():
                if getattr(item, 'custom_id', None):
                    ids.append(item.custom_id)
                if getattr(item, 'label', None) == 'Careers':
                    self.assertTrue(item.disabled)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(TicketControls(self.bot).is_persistent())
        self.assertIsNotNone(self.bot.tree.get_command('showcase'))
        self.assertEqual(len(self.bot.tree.get_commands()), 17)

    async def test_welcome_panel_matches_requested_layout(self):
        member = NS(id=12, mention='<@12>', guild=NS(name='Esports Business'))
        view = welcome_panel(member, self.bot.config, WELCOME_MESSAGES[0], 251)
        payload = json.dumps(view.to_components())
        self.assertIn('<:IMG_3891:1576417610185179286>', payload)
        self.assertIn('Welcome <@12> to **Esports Business**! We hope you enjoy your stay.', payload)
        self.assertIsNone(view.children[0].accent_colour)
        buttons = [item for item in view.walk_children() if isinstance(item, discord.ui.Button)]
        self.assertEqual(buttons[0].label, 'Members: 251')
        self.assertTrue(buttons[0].disabled)
        self.assertEqual(buttons[1].url, 'https://discord.com/channels/1254579248237379604/1564325646761467956')

    async def test_missing_marketplace_disables_link_and_preflight_skips_it(self):
        self.bot.config['channels']['marketplace'] = None
        view = panel(self.bot, 'dashboard')
        button = next(item for item in view.walk_children() if getattr(item, 'label', None) == 'Marketplace')
        self.assertTrue(button.disabled)
        self.assertIsNone(button.url)
        self.assertNotIn('<#None>', json.dumps(panel(self.bot, 'support').to_components()))
        guild = NS(me=discord.Object(99))
        self.bot.channel = AsyncMock(return_value=NS(name='test', guild=guild,
                                                    permissions_for=lambda _: discord.Permissions.all()))
        self.bot.staff_roles = Mock(return_value=[])
        channels = await self.bot.preflight()
        self.assertEqual(set(channels), {'dashboard', 'support', 'transcripts'})
        self.assertTrue(all(call.args[0] is not None for call in self.bot.channel.await_args_list))
        self.bot.config['channels']['marketplace'] = '123456789012345678'
        view = panel(self.bot, 'dashboard')
        button = next(item for item in view.walk_children() if getattr(item, 'label', None) == 'Marketplace')
        self.assertFalse(button.disabled)
        self.assertTrue(button.url.endswith('/123456789012345678'))

    async def test_join_sends_to_welcome_channel_and_only_mentions_joiner(self):
        member = NS(id=12, mention='<@12>', guild=NS(id=int(self.bot.config['guild_id']),
                                                   name='Esports Business', member_count=251), add_roles=AsyncMock())
        channel = NS(send=AsyncMock())
        self.bot.channel = AsyncMock(return_value=channel)
        with patch('bot.assignable_role', side_effect=lambda guild, role_id: discord.Object(int(role_id))):
            await self.bot.on_member_join(member)
            first = self.bot.last_welcome_greeting
            await self.bot.on_member_join(member)
        self.assertEqual([call.args[0].id for call in member.add_roles.await_args_list],
                         [1564362600874254368, 1564325606907453532] * 2)
        self.assertTrue(all(call.kwargs['atomic'] for call in member.add_roles.await_args_list))
        self.assertNotEqual(first, self.bot.last_welcome_greeting)
        self.bot.channel.assert_awaited_with('1564325669264167059')
        mentions = channel.send.await_args.kwargs['allowed_mentions'].to_dict()
        self.assertEqual(mentions['users'], [12])
        self.assertNotIn('everyone', mentions.get('parse', []))
        self.assertNotIn('roles', mentions.get('parse', []))
        self.assertTrue(self.bot.intents.members)

    async def test_joins_in_other_servers_are_ignored(self):
        self.bot.channel = AsyncMock()
        await self.bot.on_member_join(NS(guild=NS(id=123)))
        self.bot.channel.assert_not_awaited()

    async def test_welcome_send_failure_does_not_disable_tickets(self):
        member = NS(id=12, mention='<@12>', guild=NS(id=int(self.bot.config['guild_id']),
                                                   name='Esports Business', member_count=251), add_roles=AsyncMock())
        self.bot.channel = AsyncMock(side_effect=discord.Forbidden(NS(status=403, reason='Forbidden'), 'Missing Permissions'))
        with self.assertLogs('esports', level='ERROR'), patch('bot.assignable_role', side_effect=lambda guild, role_id: discord.Object(int(role_id))):
            await self.bot.on_member_join(member)
        self.assertTrue(self.bot.ready_for_tickets)
        self.assertIsNone(self.bot.last_welcome_greeting)

    async def test_join_role_failure_still_assigns_other_role_and_welcomes(self):
        for failed_role in (1564362600874254368, 1564325606907453532):
            with self.subTest(failed_role=failed_role):
                member = NS(id=12, mention='<@12>', guild=NS(id=int(self.bot.config['guild_id']),
                            name='Esports Business', member_count=251), add_roles=AsyncMock())
                async def add_role(role, **kwargs):
                    if role.id == failed_role:
                        raise discord.Forbidden(NS(status=403, reason='Forbidden'), 'Missing Permissions')
                member.add_roles.side_effect = add_role
                channel = NS(send=AsyncMock())
                self.bot.channel = AsyncMock(return_value=channel)
                with self.assertLogs('esports', level='ERROR'), patch('bot.assignable_role',
                        side_effect=lambda guild, role_id: discord.Object(int(role_id))):
                    await self.bot.on_member_join(member)
                self.assertEqual([call.args[0].id for call in member.add_roles.await_args_list],
                                 [1564362600874254368, 1564325606907453532])
                channel.send.assert_awaited_once()
                self.assertTrue(self.bot.ready_for_tickets)

    async def test_welcome_fallback_keeps_message_content_intent(self):
        fallback = EsportsBot(load_config(), Path(self.tmp.name) / 'fallback.db', enable_member_events=False)
        try:
            self.assertFalse(fallback.intents.members)
            self.assertTrue(fallback.intents.message_content)
        finally:
            await fallback.close()

    async def test_ten_distinct_random_greetings_avoid_immediate_repeat(self):
        self.assertEqual(len(WELCOME_MESSAGES), 10)
        self.assertEqual(len(set(WELCOME_MESSAGES)), 10)
        with patch('welcome.random.choice', side_effect=lambda options: options[0]) as choose:
            for previous in WELCOME_MESSAGES:
                selected = choose_greeting(previous)
                self.assertNotEqual(selected, previous)
                self.assertEqual(set(choose.call_args.args[0]), set(WELCOME_MESSAGES) - {previous})

    async def test_verification_panel_is_persistent_and_has_banner_and_button(self):
        view = verification_panel(self.bot)
        self.assertTrue(view.is_persistent())
        self.assertIsNone(view.children[0].accent_colour)
        payload = json.dumps(view.to_components())
        self.assertIn(self.bot.config['branding']['banner_url'], payload)
        self.assertIn(self.bot.config['branding']['verification_url'], payload)
        self.assertNotIn('esports:verify:v1', payload)
        self.assertNotIn('footer.png', payload)
        self.assertIn('Esports Business', payload)
        self.assertNotIn('Esports Business', payload)
        self.assertIn('Esports Business', json.dumps(panel(self.bot, 'dashboard').to_components()))
        self.assertEqual(TicketForm(self.bot, 'general').title, 'Esports Business • Open a ticket')

    async def test_verification_panel_refresh_recovers_without_saved_message(self):
        candidate = NS(id=12345, author=NS(id=99), edit=AsyncMock(), components=[
            NS(to_dict=lambda: {'type': 2, 'url': self.bot.config['branding']['verification_url']})])
        async def history(**kwargs):
            yield candidate
        send = AsyncMock(return_value=NS(id=54321))
        self.bot.channel = AsyncMock(return_value=NS(history=history, send=send))
        await EsportsBot.refresh_existing_panels(self.bot)
        send.assert_awaited_once()
        marketplace = self.bot.store.db.execute("SELECT message_id FROM panels WHERE name='marketplace'").fetchone()
        self.assertEqual(marketplace['message_id'], 54321)
        candidate.edit.assert_awaited_once()
        self.assertIn('Esports Business', json.dumps(candidate.edit.await_args.kwargs['view'].to_components()))
        saved = self.bot.store.db.execute('SELECT message_id FROM panels WHERE name=?',
            ('verification:1564362674991534090',)).fetchone()
        self.assertEqual(saved['message_id'], 12345)

    async def test_old_verify_button_redirects_without_granting_access(self):
        interaction = self.interaction()
        role = discord.Object(1564362600874254368)
        member = NS(roles=[role, discord.Object(88)], remove_roles=AsyncMock())
        interaction.guild = NS(fetch_member=AsyncMock(return_value=member))
        self.bot.valid_interaction = AsyncMock(return_value=True)
        with patch('bot.unverified_role', return_value=role):
            await self.bot.verify_member(interaction)
        interaction.guild.fetch_member.assert_not_awaited()
        member.remove_roles.assert_not_awaited()
        self.assertIn(self.bot.config['branding']['verification_url'], interaction.followup.send.await_args.args[0])

    async def test_already_verified_member_has_no_roles_changed(self):
        interaction = self.interaction()
        member = NS(roles=[discord.Object(88)], remove_roles=AsyncMock())
        interaction.guild = NS(fetch_member=AsyncMock(return_value=member))
        self.bot.valid_interaction = AsyncMock(return_value=True)
        with patch('bot.unverified_role', return_value=discord.Object(1564362600874254368)):
            await self.bot.verify_member(interaction)
        member.remove_roles.assert_not_awaited()
        self.assertIn('signing in with Discord', interaction.followup.send.await_args.args[0])

    async def test_verification_failure_is_not_reported_as_success(self):
        interaction = self.interaction()
        role = discord.Object(1564362600874254368)
        member = NS(roles=[role], remove_roles=AsyncMock(side_effect=discord.Forbidden(
            NS(status=403, reason='Forbidden'), 'Missing Permissions')))
        interaction.guild = NS(fetch_member=AsyncMock(return_value=member))
        self.bot.valid_interaction = AsyncMock(return_value=True)
        with patch('bot.unverified_role', return_value=role):
            await self.bot.verify_member(interaction)
        member.remove_roles.assert_not_awaited()
        self.assertNotIn('You’re verified', interaction.followup.send.await_args.args[0])

    async def test_ticket_menu_matches_reference(self):
        view = panel(self.bot, 'support')
        select = next(item for item in view.walk_children() if isinstance(item, discord.ui.Select))
        self.assertEqual([o.label for o in select.options], ['General Support', 'Ownership Support', 'Paid Ad/SPGW'])

    async def test_new_tickets_ping_only_their_assigned_staff_and_opener_once(self):
        staff_roles = {}
        for role_id in (1564325589827977330, 1569413223558680686):
            role = Mock(spec=discord.Role, id=role_id, managed=False)
            staff_roles[role_id] = role
        for index, (kind, expected_role_id) in enumerate((
                ('general', 1564325589827977330),
                ('ownership', 1569413223558680686),
                ('paid', 1564325589827977330))):
            with self.subTest(kind=kind):
                interaction = self.interaction()
                interaction.user = discord.Object(5)
                channel = NS(id=100 + index, mention=f'<#{100 + index}>', send=AsyncMock())
                interaction.guild = NS(default_role=discord.Object(1), me=discord.Object(99),
                    get_role=staff_roles.get, create_text_channel=AsyncMock(return_value=channel))
                archive = NS(permissions_for=lambda _: NS(view_channel=True, send_messages=True, attach_files=True))
                self.bot.valid_interaction = AsyncMock(return_value=True)
                self.bot.channel = AsyncMock(side_effect=[NS(), archive, channel])
                await self.bot.open_ticket(interaction, kind, '@everyone <@&999>', '<@123> @here')
                message = channel.send.await_args.kwargs
                self.assertIn(f'<@&{expected_role_id}>', message['content'])
                self.assertNotIn('@everyone', message['content'])
                mentions = message['allowed_mentions'].to_dict()
                self.assertEqual(mentions['roles'], [expected_role_id])
                self.assertEqual(mentions['users'], [5])
                self.assertEqual(mentions['parse'], [])
                self.assertFalse(mentions.get('replied_user', False))
                self.assertIsInstance(message['view'], TicketControls)
                overwrites = interaction.guild.create_text_channel.await_args.kwargs['overwrites']
                self.assertTrue(overwrites[staff_roles[expected_role_id]].view_channel)
                other_role_id = next(role_id for role_id in staff_roles if role_id != expected_role_id)
                self.assertNotIn(f'<@&{other_role_id}>', message['content'])
                self.assertNotIn(staff_roles[other_role_id], overwrites)
                await self.bot.open_ticket(interaction, kind, 'Duplicate request', 'No extra staff ping')
                channel.send.assert_awaited_once()
                interaction.guild.create_text_channel.assert_awaited_once()
        self.assertEqual(self.bot.allowed_mentions.to_dict()['parse'], [])

    async def test_simultaneous_claims_have_one_winner(self):
        self.bot.store.add_ticket(100, 1, 'general')
        self.bot.ticket_access = AsyncMock(return_value=self.bot.store.ticket(100))
        first, second = self.interaction(), self.interaction()
        first.channel = second.channel = NS(send=AsyncMock())
        second.user.id = 6
        await asyncio.gather(self.bot.claim_ticket(first), self.bot.claim_ticket(second))
        self.assertIn(self.bot.store.ticket(100)['claimed_by'], (5, 6))
        self.assertEqual(first.channel.send.await_count, 1)

    async def closure_fixture(self):
        self.bot.store.add_ticket(100, 1, 'general')
        self.bot.ticket_access = AsyncMock(return_value=self.bot.store.ticket(100))
        channel = NS(id=100, name='general-1', overwrites={}, edit=AsyncMock(), delete=AsyncMock(),
                     guild=NS(filesize_limit=10_000_000))
        archive = NS(send=AsyncMock())
        self.bot.channel = AsyncMock(side_effect=[channel, archive])
        path = Path(self.tmp.name) / 'transcript.html'
        path.write_text('<html>Test transcript</html>')
        return channel, archive, path

    async def test_failed_upload_never_deletes_channel(self):
        channel, archive, path = await self.closure_fixture()
        archive.send.side_effect = RuntimeError('Simulated failed upload')
        with patch('bot.export_transcript', AsyncMock(return_value=([path], 1))), \
             patch('bot.restore_overwrites', AsyncMock()) as restore, self.assertLogs('esports', level='ERROR'):
            await self.bot.close_ticket(self.interaction(), 'Resolved')
        channel.delete.assert_not_awaited()
        restore.assert_awaited_once()
        self.assertEqual(self.bot.store.ticket(100)['status'], 'open')

    async def test_history_failure_never_deletes_channel(self):
        channel, archive, path = await self.closure_fixture()
        with patch('bot.export_transcript', AsyncMock(side_effect=RuntimeError('History unavailable'))), \
             patch('bot.restore_overwrites', AsyncMock()), self.assertLogs('esports', level='ERROR'):
            await self.bot.close_ticket(self.interaction(), 'Resolved')
        channel.delete.assert_not_awaited()
        archive.send.assert_not_awaited()

    async def test_delete_runs_only_after_every_part_uploaded(self):
        channel, archive, path = await self.closure_fixture()
        events = []
        async def uploaded(**kwargs):
            self.assertNotIn('content', kwargs)
            self.assertEqual(kwargs['embed'].title, 'Ticket Transcript')
            self.assertNotIn('color', kwargs['embed'].to_dict())
            self.assertTrue(kwargs['file'].filename.endswith('.zip'))
            with zipfile.ZipFile(kwargs['file'].fp) as archive_file:
                self.assertEqual(archive_file.read('transcript.html'), b'<html>Test transcript</html>')
            events.append('uploaded')
        async def deleted(**kwargs):
            events.append('deleted')
        archive.send.side_effect = uploaded
        channel.delete.side_effect = deleted
        with patch('bot.export_transcript', AsyncMock(return_value=([path, path], 2))):
            await self.bot.close_ticket(self.interaction(), 'Resolved')
        self.assertEqual(events, ['uploaded', 'uploaded', 'deleted'])
        self.assertEqual(self.bot.store.ticket(100)['status'], 'closed')

    async def test_existing_ownership_ticket_permissions_are_replaced(self):
        owner, staff = discord.Object(12), discord.Object(1569413223558680686)
        guild = NS(default_role=discord.Object(1), me=discord.Object(99), get_member=lambda _: owner)
        category = NS(id=500, guild=guild)
        ticket_channel = Mock(spec=discord.TextChannel)
        ticket_channel.id = 100
        ticket_channel.category_id = 500
        ticket_channel.topic = 'Esports Business | Ownership Support | Owner: 12'
        ticket_channel.edit = AsyncMock()
        unrelated = Mock(spec=discord.TextChannel)
        unrelated.id = 101
        unrelated.category_id = 500
        unrelated.topic = 'Unrelated channel'
        unrelated.edit = AsyncMock()
        rebranded = Mock(spec=discord.TextChannel)
        rebranded.id = 102
        rebranded.category_id = 500
        rebranded.topic = 'Fish Community Hub | Ownership Support | Owner: 12'
        rebranded.edit = AsyncMock()
        guild.text_channels = [ticket_channel, unrelated, rebranded]
        guild.fetch_channels = AsyncMock(side_effect=discord.InvalidData(
            'Unknown channel type 20 for channel ID 1569462259506225216.'))
        self.bot.channel = AsyncMock(return_value=category)
        with patch.object(self.bot, 'staff_roles', return_value=[staff]):
            await self.bot.sync_ownership_permissions()
        overwrites = ticket_channel.edit.await_args.kwargs['overwrites']
        self.assertEqual({target.id for target in overwrites}, {1, 99, 12, 1569413223558680686})
        self.assertFalse(overwrites[guild.default_role].view_channel)
        unrelated.edit.assert_not_awaited()
        rebranded.edit.assert_awaited_once()
        guild.fetch_channels.assert_not_awaited()

    async def test_unknown_server_channel_does_not_block_ticket_startup(self):
        guild = NS(text_channels=[], fetch_channels=AsyncMock(side_effect=discord.InvalidData(
            'Unknown channel type 20 for channel ID 1569462259506225216.')))
        self.bot.channel = AsyncMock(return_value=NS(id=500, guild=guild))
        self.bot.recover_closures = AsyncMock()
        self.bot.ready_for_tickets = False
        with patch.object(self.bot, 'staff_roles', return_value=[]):
            await self.bot.on_ready()
        self.assertTrue(self.bot.ready_for_tickets)
        self.assertTrue(self.bot.started)
        guild.fetch_channels.assert_not_awaited()

    async def test_real_ownership_permission_failure_still_blocks_startup(self):
        self.bot.recover_closures = AsyncMock()
        self.bot.sync_ownership_permissions = AsyncMock(side_effect=discord.Forbidden(
            NS(status=403, reason='Forbidden'), 'Missing Permissions'))
        self.bot.ready_for_tickets = False
        with self.assertLogs('esports', level='ERROR'):
            await self.bot.on_ready()
        self.assertFalse(self.bot.ready_for_tickets)
        self.assertFalse(self.bot.started)

    async def test_restart_restores_interrupted_closure(self):
        self.bot.store.add_ticket(100, 1, 'general')
        self.bot.store.execute("UPDATE tickets SET status='closing', original_overwrites='[]' WHERE channel_id=100")
        self.bot.channel = AsyncMock(return_value=NS(id=100))
        with patch('bot.restore_overwrites', AsyncMock()) as restore:
            await self.bot.recover_closures()
        restore.assert_awaited_once()
        self.assertEqual(self.bot.store.ticket(100)['status'], 'open')

    async def test_transcript_paginates_and_keeps_messages(self):
        async def history(**kwargs):
            self.assertIsNone(kwargs['limit'])
            self.assertTrue(kwargs['oldest_first'])
            for index in range(4):
                yield NS(content=f'Message {index} ' + 'x' * 1000, author=NS(id=1), id=index,
                         created_at=datetime.now(timezone.utc), edited_at=None, attachments=[], embeds=[])
        channel = NS(id=100, name='general-1', history=history)
        self.bot.store.add_ticket(100, 1, 'general')
        paths, count = await export_transcript(channel, self.bot.store.ticket(100), NS(id=5),
                                               '<unsafe reason>', Path(self.tmp.name) / 'export', None, max_bytes=3000)
        self.assertEqual(count, 4)
        self.assertGreater(len(paths), 1)
        joined = ''.join(path.read_text(encoding='utf-8') for path in paths)
        for index in range(4):
            self.assertEqual(joined.count(f'Message {index} '), 1)
        self.assertNotIn('<unsafe reason>', joined)


if __name__ == '__main__':
    unittest.main()
