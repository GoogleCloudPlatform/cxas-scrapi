#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Stage 1 Script: Variable deduplication (<=95 cap) & N->M consolidation."""

from __future__ import annotations

import sys

from cxas_scrapi.migration.lex.cli import main

if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--stage" not in argv:
        argv = [*argv, "--stage", "stage-1"]
    sys.exit(main(argv))
