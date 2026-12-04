/// Singleton Socket.IO real-time client for FanSpace Web/Mobile.
///
/// Connects to the FastAPI + python-socketio ASGI gateway (`/socket.io`),
/// automatically re-joins active Fandom and Channel rooms after reconnections,
/// and exposes typed broadcast streams for chat, voice, donation honor,
/// membership roles, and leaderboard updates.
library;

import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:socket_io_client/socket_io_client.dart' as io;

import '../constants/app_constants.dart';

class SocketService {
  SocketService._internal();
  static final SocketService instance = SocketService._internal();

  final FlutterSecureStorage _storage = const FlutterSecureStorage();
  io.Socket? _socket;
  bool _connected = false;

  String? _activeFandomId;
  String? _activeChannelId;
  String? _activeUserId;

  final _connectionController = StreamController<bool>.broadcast();
  final _newMessageController =
      StreamController<Map<String, dynamic>>.broadcast();
  final _messageUpdatedController =
      StreamController<Map<String, dynamic>>.broadcast();
  final _messageRecalledController =
      StreamController<Map<String, dynamic>>.broadcast();
  final _messageReactionController =
      StreamController<Map<String, dynamic>>.broadcast();
  final _messagePinnedController =
      StreamController<Map<String, dynamic>>.broadcast();
  final _voiceStateController =
      StreamController<Map<String, dynamic>>.broadcast();
  final _donationHonoredController =
      StreamController<Map<String, dynamic>>.broadcast();
  final _leaderboardUpdatedController =
      StreamController<Map<String, dynamic>>.broadcast();
  final _rolesUpdatedController =
      StreamController<Map<String, dynamic>>.broadcast();

  bool get isConnected => _connected;
  String? get activeFandomId => _activeFandomId;
  String? get activeChannelId => _activeChannelId;

  Stream<bool> get onConnectionChanged => _connectionController.stream;
  Stream<Map<String, dynamic>> get onNewMessage => _newMessageController.stream;
  Stream<Map<String, dynamic>> get onMessageUpdated =>
      _messageUpdatedController.stream;
  Stream<Map<String, dynamic>> get onMessageRecalled =>
      _messageRecalledController.stream;
  Stream<Map<String, dynamic>> get onMessageReactionUpdated =>
      _messageReactionController.stream;
  Stream<Map<String, dynamic>> get onMessagePinned =>
      _messagePinnedController.stream;
  Stream<Map<String, dynamic>> get onVoiceStateUpdated =>
      _voiceStateController.stream;
  Stream<Map<String, dynamic>> get onDonationHonored =>
      _donationHonoredController.stream;
  Stream<Map<String, dynamic>> get onLeaderboardUpdated =>
      _leaderboardUpdatedController.stream;
  Stream<Map<String, dynamic>> get onRolesUpdated =>
      _rolesUpdatedController.stream;

  Future<void> connect({String? baseUrl, String? accessToken}) async {
    if (_socket != null) {
      if (!_socket!.connected) {
        _socket!.connect();
      }
      return;
    }

    String? token = accessToken;
    if (token == null) {
      try {
        token = await _storage.read(key: 'access_token');
      } catch (_) {}
    }

    final targetUrl = (baseUrl ?? AppConstants.baseUrl).trim();
    final options = io.OptionBuilder()
        .setTransports(['websocket', 'polling'])
        .enableAutoConnect()
        .enableReconnection()
        .setReconnectionAttempts(999999)
        .setReconnectionDelay(1500)
        .setReconnectionDelayMax(10000)
        .setAuth({
          if (token != null && token.isNotEmpty) 'token': token,
        })
        .build();

    final socket = io.io(targetUrl, options);
    _socket = socket;

    socket.onConnect((_) {
      _connected = true;
      _connectionController.add(true);
      _rejoinActiveRooms();
    });

    socket.onDisconnect((_) {
      _connected = false;
      _connectionController.add(false);
    });

    socket.onConnectError((_) {
      _connected = false;
      _connectionController.add(false);
    });

    const events = <String>[
      'new_message',
      'message_updated',
      'message_recalled',
      'message_reaction_updated',
      'message_pinned',
      'voice_state_updated',
      'donation_honored',
      'fandom_leaderboard_updated',
      'fandom_roles_updated',
    ];
    for (final eventName in events) {
      socket.on(eventName, (data) => dispatchEvent(eventName, data));
    }
  }

  void _rejoinActiveRooms() {
    if (_socket == null || !_connected) return;
    if (_activeFandomId != null) {
      _socket!.emit('join_fandom', {'fandom_id': _activeFandomId});
    }
    if (_activeChannelId != null) {
      _socket!.emit('join_channel', {
        'channel_id': _activeChannelId,
        if (_activeUserId != null) 'user_id': _activeUserId,
      });
    }
  }

  void joinFandom(String fandomId) {
    if (_activeFandomId != null && _activeFandomId != fandomId) {
      leaveFandom(_activeFandomId!);
    }
    _activeFandomId = fandomId;
    if (_socket != null && _connected) {
      _socket!.emit('join_fandom', {'fandom_id': fandomId});
    }
  }

  void leaveFandom(String fandomId) {
    if (_socket != null && _connected) {
      _socket!.emit('leave_fandom', {'fandom_id': fandomId});
    }
    if (_activeFandomId == fandomId) {
      _activeFandomId = null;
    }
  }

  void joinChannel(String channelId, {String? userId}) {
    if (_activeChannelId != null && _activeChannelId != channelId) {
      leaveChannel(_activeChannelId!, userId: _activeUserId);
    }
    _activeChannelId = channelId;
    _activeUserId = userId;
    if (_socket != null && _connected) {
      _socket!.emit('join_channel', {
        'channel_id': channelId,
        'user_id': ?userId,
      });
    }
  }

  void leaveChannel(String channelId, {String? userId}) {
    if (_socket != null && _connected) {
      _socket!.emit('leave_channel', {
        'channel_id': channelId,
        'user_id': ?userId,
      });
    }
    if (_activeChannelId == channelId) {
      _activeChannelId = null;
    }
  }

  void emitTypingStart(String channelId, String displayName) {
    if (_socket != null && _connected) {
      _socket!.emit('typing_start', {
        'channel_id': channelId,
        'display_name': displayName,
      });
    }
  }

  void emitTypingStop(String channelId, String displayName) {
    if (_socket != null && _connected) {
      _socket!.emit('typing_stop', {
        'channel_id': channelId,
        'display_name': displayName,
      });
    }
  }

  void disconnect() {
    _socket?.dispose();
    _socket = null;
    _connected = false;
    _activeFandomId = null;
    _activeChannelId = null;
    _activeUserId = null;
    _connectionController.add(false);
  }

  @visibleForTesting
  void setConnectedForTesting(bool connected) {
    _connected = connected;
    _connectionController.add(connected);
  }

  @visibleForTesting
  void dispatchEvent(String eventName, dynamic rawData) {
    if (rawData is! Map) return;
    final payload = Map<String, dynamic>.from(rawData);
    switch (eventName) {
      case 'new_message':
        _newMessageController.add(payload);
        break;
      case 'message_updated':
        _messageUpdatedController.add(payload);
        break;
      case 'message_recalled':
        _messageRecalledController.add(payload);
        break;
      case 'message_reaction_updated':
        _messageReactionController.add(payload);
        break;
      case 'message_pinned':
        _messagePinnedController.add(payload);
        break;
      case 'voice_state_updated':
        _voiceStateController.add(payload);
        break;
      case 'donation_honored':
        _donationHonoredController.add(payload);
        break;
      case 'fandom_leaderboard_updated':
        _leaderboardUpdatedController.add(payload);
        break;
      case 'fandom_roles_updated':
        _rolesUpdatedController.add(payload);
        break;
    }
  }
}
