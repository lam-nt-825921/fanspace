/// Dialog allowing members to send a Direct Donation to the Fandom Creator via SePay VietQR.
library;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:provider/provider.dart';

import '../../../core/theme/app_theme.dart';
import '../../../models/fandom_model.dart';
import '../../../providers/fandom_provider.dart';
import '../sepay_checkout_dialog.dart';

class DirectDonationDialog extends StatefulWidget {
  final String fandomIdentifier;
  final String fandomName;
  final String? targetChannelId;

  const DirectDonationDialog({
    super.key,
    required this.fandomIdentifier,
    required this.fandomName,
    this.targetChannelId,
  });

  @override
  State<DirectDonationDialog> createState() => _DirectDonationDialogState();
}

class _DirectDonationDialogState extends State<DirectDonationDialog> {
  static const List<int> _presetAmounts = [10000, 20000, 50000, 100000, 200000];

  final _amountCtrl = TextEditingController(text: '50000');
  final _messageCtrl = TextEditingController();
  int _selectedPreset = 50000;
  bool _submitting = false;
  String? _error;

  @override
  void dispose() {
    _amountCtrl.dispose();
    _messageCtrl.dispose();
    super.dispose();
  }

  String _formatVnd(int amount) {
    final s = amount.toString();
    final buf = StringBuffer();
    for (int i = 0; i < s.length; i++) {
      if (i > 0 && (s.length - i) % 3 == 0) buf.write('.');
      buf.write(s[i]);
    }
    buf.write('đ');
    return buf.toString();
  }

  Future<void> _submitDonation() async {
    final parsed = int.tryParse(_amountCtrl.text.trim()) ?? 0;
    if (parsed < 2000 || parsed > 100000000) {
      setState(() {
        _error = 'Số tiền ủng hộ phải từ 2.000đ đến 100.000.000đ.';
      });
      return;
    }

    setState(() {
      _submitting = true;
      _error = null;
    });

    final provider = context.read<FandomProvider>();
    final res = await provider.createDirectDonationOrder(
      identifier: widget.fandomIdentifier,
      amountVnd: parsed,
      donationMessage: _messageCtrl.text.trim(),
      targetChannelId: widget.targetChannelId,
    );

    if (!mounted) return;
    if (res['success'] != true || res['order'] is! PaymentOrderModel) {
      setState(() {
        _submitting = false;
        _error = res['error']?.toString() ?? 'Không thể tạo đơn ủng hộ.';
      });
      return;
    }

    final order = res['order'] as PaymentOrderModel;
    final syntheticTier = MembershipTierModel(
      id: order.id,
      fandomId: order.fandomId,
      name: 'Ủng hộ trực tiếp Creator',
      tierLevel: 1,
      colorHex: '#FF9800',
      priority: 1,
      permissionsBitmask: 0,
      membershipPerksBitmask: 0,
      priceFiatVnd: order.amountVnd,
      durationDays: 0,
    );

    Navigator.of(context).pop(false);
    await showDialog<bool>(
      context: context,
      barrierDismissible: false,
      builder: (_) => SepayCheckoutDialog(
        fandomIdentifier: widget.fandomIdentifier,
        fandomName: widget.fandomName,
        tier: syntheticTier,
        initialOrder: order,
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final palette = context.palette;

    return AlertDialog(
      backgroundColor: palette.surface,
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
      title: Row(
        children: [
          const Icon(Icons.volunteer_activism_rounded, color: Colors.amber),
          const SizedBox(width: 10),
          Expanded(
            child: Text(
              'Ủng hộ trực tiếp Creator',
              style: TextStyle(
                color: palette.textPrimary,
                fontSize: 18,
                fontWeight: FontWeight.bold,
              ),
            ),
          ),
        ],
      ),
      content: SizedBox(
        width: 420,
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              'Lượt ủng hộ thành công qua SePay sẽ hiển thị thông báo vinh danh thời gian thực trong phòng giao lưu và cộng vào Bảng xếp hạng.',
              style: TextStyle(color: palette.textSecondary, fontSize: 13),
            ),
            const SizedBox(height: 14),
            Wrap(
              spacing: 8,
              runSpacing: 8,
              children: _presetAmounts.map((amt) {
                final selected = _selectedPreset == amt;
                return ChoiceChip(
                  label: Text(_formatVnd(amt)),
                  selected: selected,
                  onSelected: (_) {
                    setState(() {
                      _selectedPreset = amt;
                      _amountCtrl.text = amt.toString();
                    });
                  },
                );
              }).toList(),
            ),
            const SizedBox(height: 14),
            TextField(
              controller: _amountCtrl,
              keyboardType: TextInputType.number,
              inputFormatters: [FilteringTextInputFormatter.digitsOnly],
              decoration: const InputDecoration(
                labelText: 'Số tiền ủng hộ (VNĐ)',
                hintText: 'Tối thiểu 2.000đ',
                prefixIcon: Icon(Icons.payments_outlined),
              ),
              onChanged: (v) {
                final val = int.tryParse(v) ?? 0;
                if (_selectedPreset != val) {
                  setState(() => _selectedPreset = val);
                }
              },
            ),
            const SizedBox(height: 12),
            TextField(
              controller: _messageCtrl,
              maxLength: 250,
              maxLines: 2,
              decoration: const InputDecoration(
                labelText: 'Lời nhắn vinh danh (tùy chọn)',
                hintText: 'Gửi lời động viên tới Creator...',
                prefixIcon: Icon(Icons.message_outlined),
              ),
            ),
            if (_error != null) ...[
              const SizedBox(height: 6),
              Text(
                _error!,
                style: const TextStyle(color: AppTheme.error, fontSize: 12),
              ),
            ],
          ],
        ),
      ),
      actions: [
        TextButton(
          onPressed: _submitting ? null : () => Navigator.of(context).pop(false),
          child: const Text('Hủy'),
        ),
        FilledButton.icon(
          onPressed: _submitting ? null : _submitDonation,
          icon: _submitting
              ? const SizedBox(
                  width: 16,
                  height: 16,
                  child: CircularProgressIndicator(strokeWidth: 2),
                )
              : const Icon(Icons.qr_code_2_rounded, size: 18),
          label: const Text('Tạo mã VietQR SePay'),
        ),
      ],
    );
  }
}
