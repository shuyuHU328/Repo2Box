"""Sandbox adapters for environment preparation and isolated execution."""

from .opensandbox import CandidateError, OpenSandboxRuntime, image_output

__all__ = ["CandidateError", "OpenSandboxRuntime", "image_output"]
