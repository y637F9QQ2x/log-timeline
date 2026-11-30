"""Enumerations with the values of the real ``binaryninja.enums`` (checked by test_api_parity)."""

from __future__ import annotations

import enum


class LogLevel(enum.IntEnum):
    DebugLog = 0
    InfoLog = 1
    WarningLog = 2
    ErrorLog = 3
    AlertLog = 4


class MessageBoxButtonSet(enum.IntEnum):
    OKButtonSet = 0
    YesNoButtonSet = 1
    YesNoCancelButtonSet = 2


class MessageBoxIcon(enum.IntEnum):
    InformationIcon = 0
    QuestionIcon = 1
    WarningIcon = 2
    ErrorIcon = 3


class MessageBoxButtonResult(enum.IntEnum):
    NoButton = 0
    YesButton = 1
    OKButton = 2
    CancelButton = 3


class SettingsScope(enum.IntFlag):
    SettingsInvalidScope = 0
    SettingsAutoScope = 1
    SettingsDefaultScope = 2
    SettingsUserScope = 4
    SettingsProjectScope = 8
    SettingsResourceScope = 16


class SymbolType(enum.IntEnum):
    FunctionSymbol = 0
    ImportAddressSymbol = 1
    ImportedFunctionSymbol = 2
    DataSymbol = 3
    ImportedDataSymbol = 4
    ExternalSymbol = 5
    LibraryFunctionSymbol = 6
    SymbolicFunctionSymbol = 7
    LocalLabelSymbol = 8


class SymbolBinding(enum.IntEnum):
    NoBinding = 0
    LocalBinding = 1
    GlobalBinding = 2
    WeakBinding = 3


class HighlightStandardColor(enum.IntEnum):
    NoHighlightColor = 0
    BlueHighlightColor = 1
    GreenHighlightColor = 2
    CyanHighlightColor = 3
    RedHighlightColor = 4
    MagentaHighlightColor = 5
    YellowHighlightColor = 6
    OrangeHighlightColor = 7
    WhiteHighlightColor = 8
    BlackHighlightColor = 9


class FormInputFieldType(enum.IntEnum):
    LabelFormField = 0
    SeparatorFormField = 1
    TextLineFormField = 2
    MultilineTextFormField = 3
    IntegerFormField = 4
    AddressFormField = 5
    ChoiceFormField = 6
    OpenFileNameFormField = 7
    SaveFileNameFormField = 8
    DirectoryNameFormField = 9
    CheckboxFormField = 10


class BinaryViewEventType(enum.IntEnum):
    BinaryViewFinalizationEvent = 0
    BinaryViewInitialAnalysisCompletionEvent = 1


class PluginCommandType(enum.IntEnum):
    DefaultPluginCommand = 0
    AddressPluginCommand = 1
    RangePluginCommand = 2
    FunctionPluginCommand = 3
    LowLevelILFunctionPluginCommand = 4
    LowLevelILInstructionPluginCommand = 5
    MediumLevelILFunctionPluginCommand = 6
    MediumLevelILInstructionPluginCommand = 7
    HighLevelILFunctionPluginCommand = 8
    HighLevelILInstructionPluginCommand = 9
    ProjectPluginCommand = 10
    GlobalPluginCommand = 11


class SegmentFlag(enum.IntFlag):
    SegmentExecutable = 1
    SegmentWritable = 2
    SegmentReadable = 4
    SegmentContainsData = 8
    SegmentContainsCode = 16
    SegmentDenyWrite = 32
    SegmentDenyExecute = 64


class SectionSemantics(enum.IntEnum):
    DefaultSectionSemantics = 0
    ReadOnlyCodeSectionSemantics = 1
    ReadOnlyDataSectionSemantics = 2
    ReadWriteDataSectionSemantics = 3
    ExternalSectionSemantics = 4
