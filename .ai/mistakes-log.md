## 2026-12-03 - Test imports from another checkout

**Mistake**: Reported the suite green only with an explicit `PYTHONPATH`, missing that the normal test command imported an editable installation from the original checkout and failed eight tests.
**Correct behavior**: Verify the default test command imports the current checkout and passes without a shell path override.
**Trigger**: Testing a worktree with a virtual environment shared with another checkout.
**Scope**: project
