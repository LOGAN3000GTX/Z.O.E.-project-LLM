#!/usr/bin/env python3
"""Stands in for the llama-server binary in tests: accepts llama-server's flags, runs the mock.
Simulates speed from the model file name: '2B' models are slower than '0.8B' ones."""
import os, subprocess, sys, time
args = sys.argv[1:]
port = args[args.index("--port") + 1]
model = args[args.index("-m") + 1]
time.sleep(0.5)  # "model loading"
here = os.path.dirname(os.path.abspath(__file__))
env = dict(os.environ, MOCK_DELAY="0.06" if "2B" in model else "0.01")
os.execvpe(sys.executable, [sys.executable, os.path.join(here, "mock_llama_server.py"), "--port", port], env)
