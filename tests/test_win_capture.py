import struct
import unittest
import numpy as np
from gigaam_dictate.win_capture import parse_mix_format, decode_pcm

class MixFormatTests(unittest.TestCase):
    def test_float_stereo_extensible(self):
        raw = struct.pack('<HHIIHHH', 0xFFFE, 2, 48000, 384000, 8, 32, 22)
        raw += struct.pack('<HI', 32, 3) + bytes.fromhex('0300000000001000800000aa00389b71')
        self.assertEqual(parse_mix_format(raw), (3, 2, 48000, 8, 32))
        np.testing.assert_array_equal(decode_pcm(struct.pack('<ff', .25, -.25), 3, 32, 2), [[.25, -.25]])

    def test_pcm16_and_pcm24(self):
        raw = struct.pack('<HHIIHHH', 1, 1, 48000, 96000, 2, 16, 0)
        self.assertEqual(parse_mix_format(raw), (1, 1, 48000, 2, 16))
        np.testing.assert_array_equal(decode_pcm(struct.pack('<hh', -32768, 16384), 1, 16, 1), [[-1.0], [.5]])
        np.testing.assert_array_equal(decode_pcm(bytes.fromhex('000080000040'), 1, 24, 1), [[-1.0], [.5]])

    def test_bad_format_rejected(self):
        with self.assertRaises(ValueError):
            parse_mix_format(struct.pack('<HHIIHHH', 6, 1, 48000, 48000, 1, 8, 0))
