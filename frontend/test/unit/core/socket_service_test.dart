import 'package:flutter_test/flutter_test.dart';
import 'package:frontend/core/realtime/socket_service.dart';

void main() {
  group('SocketService real-time event streams', () {
    final socket = SocketService.instance;

    tearDown(() {
      socket.disconnect();
    });

    test('dispatches chat, voice, donation, role, and leaderboard events', () async {
      final newMessages = <Map<String, dynamic>>[];
      final voiceEvents = <Map<String, dynamic>>[];
      final donations = <Map<String, dynamic>>[];
      final leaderboards = <Map<String, dynamic>>[];
      final roleUpdates = <Map<String, dynamic>>[];

      final s1 = socket.onNewMessage.listen(newMessages.add);
      final s2 = socket.onVoiceStateUpdated.listen(voiceEvents.add);
      final s3 = socket.onDonationHonored.listen(donations.add);
      final s4 = socket.onLeaderboardUpdated.listen(leaderboards.add);
      final s5 = socket.onRolesUpdated.listen(roleUpdates.add);

      socket.dispatchEvent('new_message', {'id': 'm1', 'channel_id': 'c1', 'content': 'Xin chào'});
      socket.dispatchEvent('voice_state_updated', {'channel_id': 'v1', 'action': 'raise_hand'});
      socket.dispatchEvent('donation_honored', {'fandom_id': 'f1', 'amount_vnd': 50000});
      socket.dispatchEvent('fandom_leaderboard_updated', {'fandom_id': 'f1', 'spending_leaderboard': []});
      socket.dispatchEvent('fandom_roles_updated', {'fandom_id': 'f1', 'action': 'membership_activated'});

      await Future<void>.delayed(Duration.zero);

      expect(newMessages.length, 1);
      expect(newMessages.first['id'], 'm1');
      expect(voiceEvents.length, 1);
      expect(voiceEvents.first['channel_id'], 'v1');
      expect(donations.length, 1);
      expect(donations.first['amount_vnd'], 50000);
      expect(leaderboards.length, 1);
      expect(leaderboards.first['fandom_id'], 'f1');
      expect(roleUpdates.length, 1);
      expect(roleUpdates.first['action'], 'membership_activated');

      await s1.cancel();
      await s2.cancel();
      await s3.cancel();
      await s4.cancel();
      await s5.cancel();
    });

    test('tracks active fandom and channel rooms across join/leave', () {
      socket.joinFandom('fandom-1');
      expect(socket.activeFandomId, 'fandom-1');

      socket.joinChannel('channel-1', userId: 'user-1');
      expect(socket.activeChannelId, 'channel-1');

      socket.leaveChannel('channel-1');
      expect(socket.activeChannelId, isNull);

      socket.leaveFandom('fandom-1');
      expect(socket.activeFandomId, isNull);
    });
  });
}
