# Sourced by the pod scripts from the repo root: Rust, venv over the image's torch, sts2 bindings, CUDA check.
if ! command -v cargo >/dev/null; then
  [ -f "$HOME/.cargo/env" ] || curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal
  . "$HOME/.cargo/env"
fi
[ -d .venv ] || python -m venv .venv --system-site-packages
. .venv/bin/activate
# observation v4 is unconditional (9 potions, action space 322)
if ! python -c "import sts2; assert sts2.OBS_VERSION == 4 and hasattr(sts2, 'BatchMacroEnv')" 2>/dev/null; then
  pip install -q maturin numpy
  maturin develop --release -m crates/sts2py/Cargo.toml
fi
python -c "import sts2, torch; print('sts2 ok; torch', torch.__version__, 'cuda', torch.cuda.is_available()); assert torch.cuda.is_available()"
export STS2_DEVICE=cuda
