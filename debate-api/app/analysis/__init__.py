"""Logical-fallacy analysis of a finished debate.

- schema.py   the result shape and the rules a finding must pass
- prompt.py   what the model is told
- analyzer.py Analyzer: lines of a debate in, validated result out
- runner.py   AnalysisRunner: runs an analyzer in the background and stores the result

Callers only use AnalysisRunner.submit(). To move this to its own worker, replace
the runner with one that enqueues, and run `run_analysis` over there.
"""
