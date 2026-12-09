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

"""Amazon Lex (V2 & V1) to Google CXAS 2.0 Migration Engine."""

from __future__ import annotations

from .consolidator import LexConsolidator
from .converter import LexToCXASConverter
from .dep_analyzer import LexDependencyAnalyzer
from .lambda_translator import LambdaToCXASTranslator
from .models import (
    LexBotIR,
    LexConditionalBranch,
    LexContext,
    LexDialogAction,
    LexIntent,
    LexLambdaHandler,
    LexLocaleIR,
    LexMessageVariant,
    LexPromptSpec,
    LexSlot,
    LexSlotType,
    LexSlotTypeValue,
)
from .parser import LexParser
from .scaffolder import CXASFoundryScaffolder

__all__ = [
    "CXASFoundryScaffolder",
    "LambdaToCXASTranslator",
    "LexBotIR",
    "LexConditionalBranch",
    "LexConsolidator",
    "LexContext",
    "LexDependencyAnalyzer",
    "LexDialogAction",
    "LexIntent",
    "LexLambdaHandler",
    "LexLocaleIR",
    "LexMessageVariant",
    "LexParser",
    "LexPromptSpec",
    "LexSlot",
    "LexSlotType",
    "LexSlotTypeValue",
    "LexToCXASConverter",
]
