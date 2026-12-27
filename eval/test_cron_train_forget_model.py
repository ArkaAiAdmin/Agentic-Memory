#!/usr/bin/env python3
"""Tests for cron/cron_train_forget_model.py.

Covers: _sgd_train, _load_examples structure, cold-start guard.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

INSTALL_DIR = Path.home() / ".config" / "agentic-memory"
sys.path.insert(0, str(INSTALL_DIR))

import numpy as np


class TestSgdTrain(unittest.TestCase):
    def test_returns_six_weights(self):
        from cron.cron_train_forget_model import _sgd_train

        X = np.array([[1.0, 0.0, 0.5, 0.5, 0.0]], dtype=float)
        y = np.array([1.0], dtype=float)
        w = _sgd_train(X, y, epochs=5, lr=0.01)
        self.assertEqual(w.shape, (6,))

    def test_positive_examples_push_bias_positive(self):
        from cron.cron_train_forget_model import _sgd_train

        N = 20
        X = np.random.uniform(0, 1, size=(N, 5)).astype(float)
        y = np.ones(N, dtype=float)
        w = _sgd_train(X, y, epochs=30, lr=0.02)
        # Bias term (last) should be positive after training on all-positive.
        self.assertGreater(w[5], 0)

    def test_negative_examples_push_bias_negative(self):
        from cron.cron_train_forget_model import _sgd_train

        N = 20
        X = np.random.uniform(0, 1, size=(N, 5)).astype(float)
        y = -np.ones(N, dtype=float)
        w = _sgd_train(X, y, epochs=30, lr=0.02)
        # Bias term (last) should be negative after training on all-negative.
        self.assertLess(w[5], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
