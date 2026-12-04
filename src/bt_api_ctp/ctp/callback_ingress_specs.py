"""Frozen Trader SPI callback inventory and field allowlist specifications.

Split from ``callback_ingress.py`` so the 155-method Trader SPI inventory,
safe field allowlists, and argument name overrides live in a dedicated module.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

# Exact generated CThostFtdcTraderSpi inventory from ctp_trader_api.py.
# The source-AST test requires exact equality, so new vendor methods block the
# wrapper until their policy is reviewed and explicitly added here.
EXPECTED_TRADER_SPI_CALLBACK_NAMES = tuple(
    """
    OnFrontConnected OnFrontDisconnected OnHeartBeatWarning OnRspAuthenticate
    OnRspUserLogin OnRspUserLogout OnRspUserPasswordUpdate OnRspTradingAccountPasswordUpdate
    OnRspUserAuthMethod OnRspGenUserCaptcha OnRspGenUserText OnRspOrderInsert
    OnRspParkedOrderInsert OnRspParkedOrderAction OnRspOrderAction OnRspQryMaxOrderVolume
    OnRspSettlementInfoConfirm OnRspRemoveParkedOrder OnRspRemoveParkedOrderAction
    OnRspExecOrderInsert OnRspExecOrderAction OnRspForQuoteInsert OnRspQuoteInsert
    OnRspQuoteAction OnRspBatchOrderAction OnRspOptionSelfCloseInsert OnRspOptionSelfCloseAction
    OnRspCombActionInsert OnRspQryOrder OnRspQryTrade OnRspQryInvestorPosition
    OnRspQryTradingAccount OnRspQryInvestor OnRspQryTradingCode OnRspQryInstrumentMarginRate
    OnRspQryInstrumentCommissionRate OnRspQryExchange OnRspQryProduct OnRspQryInstrument
    OnRspQryDepthMarketData OnRspQryTraderOffer OnRspQrySettlementInfo OnRspQryTransferBank
    OnRspQryInvestorPositionDetail OnRspQryNotice OnRspQrySettlementInfoConfirm
    OnRspQryInvestorPositionCombineDetail OnRspQryCFMMCTradingAccountKey OnRspQryEWarrantOffset
    OnRspQryInvestorProductGroupMargin OnRspQryExchangeMarginRate OnRspQryExchangeMarginRateAdjust
    OnRspQryExchangeRate OnRspQrySecAgentACIDMap OnRspQryProductExchRate OnRspQryProductGroup
    OnRspQryMMInstrumentCommissionRate OnRspQryMMOptionInstrCommRate
    OnRspQryInstrumentOrderCommRate OnRspQrySecAgentTradingAccount OnRspQrySecAgentCheckMode
    OnRspQrySecAgentTradeInfo OnRspQryOptionInstrTradeCost OnRspQryOptionInstrCommRate
    OnRspQryExecOrder OnRspQryForQuote OnRspQryQuote OnRspQryOptionSelfClose
    OnRspQryInvestUnit OnRspQryCombInstrumentGuard OnRspQryCombAction OnRspQryTransferSerial
    OnRspQryAccountregister OnRspError OnRtnOrder OnRtnTrade OnErrRtnOrderInsert
    OnErrRtnOrderAction OnRtnInstrumentStatus OnRtnBulletin OnRtnTradingNotice
    OnRtnErrorConditionalOrder OnRtnExecOrder OnErrRtnExecOrderInsert OnErrRtnExecOrderAction
    OnErrRtnForQuoteInsert OnRtnQuote OnErrRtnQuoteInsert OnErrRtnQuoteAction
    OnRtnForQuoteRsp OnRtnCFMMCTradingAccountToken OnErrRtnBatchOrderAction OnRtnOptionSelfClose
    OnErrRtnOptionSelfCloseInsert OnErrRtnOptionSelfCloseAction OnRtnCombAction
    OnErrRtnCombActionInsert OnRspQryContractBank OnRspQryParkedOrder OnRspQryParkedOrderAction
    OnRspQryTradingNotice OnRspQryBrokerTradingParams OnRspQryBrokerTradingAlgos
    OnRspQueryCFMMCTradingAccountToken OnRtnFromBankToFutureByBank OnRtnFromFutureToBankByBank
    OnRtnRepealFromBankToFutureByBank OnRtnRepealFromFutureToBankByBank
    OnRtnFromBankToFutureByFuture OnRtnFromFutureToBankByFuture
    OnRtnRepealFromBankToFutureByFutureManual OnRtnRepealFromFutureToBankByFutureManual
    OnRtnQueryBankBalanceByFuture OnErrRtnBankToFutureByFuture OnErrRtnFutureToBankByFuture
    OnErrRtnRepealBankToFutureByFutureManual OnErrRtnRepealFutureToBankByFutureManual
    OnErrRtnQueryBankBalanceByFuture OnRtnRepealFromBankToFutureByFuture
    OnRtnRepealFromFutureToBankByFuture OnRspFromBankToFutureByFuture
    OnRspFromFutureToBankByFuture OnRspQueryBankAccountMoneyByFuture OnRtnOpenAccountByBank
    OnRtnCancelAccountByBank OnRtnChangeAccountByBank OnRspQryClassifiedInstrument
    OnRspQryCombPromotionParam OnRspQryRiskSettleInvstPosition OnRspQryRiskSettleProductStatus
    OnRspQrySPBMFutureParameter OnRspQrySPBMOptionParameter OnRspQrySPBMIntraParameter
    OnRspQrySPBMInterParameter OnRspQrySPBMPortfDefinition OnRspQrySPBMInvestorPortfDef
    OnRspQryInvestorPortfMarginRatio OnRspQryInvestorProdSPBMDetail
    OnRspQryInvestorCommoditySPMMMargin OnRspQryInvestorCommodityGroupSPMMMargin
    OnRspQrySPMMInstParam OnRspQrySPMMProductParam OnRspQrySPBMAddOnInterParameter
    OnRspQryRCAMSCombProductInfo OnRspQryRCAMSInstrParameter OnRspQryRCAMSIntraParameter
    OnRspQryRCAMSInterParameter OnRspQryRCAMSShortOptAdjustParam
    OnRspQryRCAMSInvestorCombPosition OnRspQryInvestorProdRCAMSMargin
    OnRspQryRULEInstrParameter OnRspQryRULEIntraParameter OnRspQryRULEInterParameter
    OnRspQryInvestorProdRULEMargin OnRspQryInvestorPortfSetting
    """.split()
)

_PRE_LOGIN_NAMES = ("OnFrontConnected", "OnRspAuthenticate", "OnRspUserLogin")
_ROUTEABLE_NAMES = (
    "OnRtnOrder",
    "OnRtnTrade",
    "OnRspOrderInsert",
    "OnErrRtnOrderInsert",
    "OnRspOrderAction",
    "OnErrRtnOrderAction",
)
_LIFECYCLE_POISON_NAMES = ("OnFrontDisconnected",)
_CONDITIONAL_QUERY_ERROR_NAMES = ("OnRspError",)
_AUDIT_INFORMATIONAL_NAMES = (
    "OnHeartBeatWarning",
    "OnRtnInstrumentStatus",
    "OnRtnBulletin",
    "OnRtnTradingNotice",
)
_AUDIT_QUERY_NAMES = tuple(
    name for name in EXPECTED_TRADER_SPI_CALLBACK_NAMES if name.startswith("OnRspQry")
)
_EXPLICIT_QUERY_AUDIT_NAMES = ("OnRspQryMaxOrderVolume",)

_UNSUPPORTED_FINANCIAL_NAMES = tuple(
    name
    for name in EXPECTED_TRADER_SPI_CALLBACK_NAMES
    if name
    not in set(
        _PRE_LOGIN_NAMES
        + _ROUTEABLE_NAMES
        + _LIFECYCLE_POISON_NAMES
        + _CONDITIONAL_QUERY_ERROR_NAMES
        + _AUDIT_INFORMATIONAL_NAMES
        + _AUDIT_QUERY_NAMES
        + _EXPLICIT_QUERY_AUDIT_NAMES
    )
)

_SAFE_RSP_INFO_FIELDS = ("ErrorID",)
_SAFE_ORDER_FIELDS = (
    "BrokerID",
    "InvestorID",
    "UserID",
    "InstrumentID",
    "ExchangeID",
    "OrderRef",
    "OrderSysID",
    "RequestID",
    "FrontID",
    "SessionID",
    "TradingDay",
    "SequenceNo",
    "NotifySequence",
    "Direction",
    "CombOffsetFlag",
    "CombHedgeFlag",
    "OrderStatus",
    "OrderSubmitStatus",
    "VolumeTotalOriginal",
    "VolumeTotal",
    "VolumeTraded",
    "LimitPrice",
)
_SAFE_INPUT_ORDER_FIELDS = (
    "BrokerID",
    "InvestorID",
    "UserID",
    "InstrumentID",
    "ExchangeID",
    "OrderRef",
    "RequestID",
)
# Every non-reserved CThostFtdcTradeField property is listed explicitly.
# SWIG reserve slots are omitted; account identity fields support exact local
# order/trade correlation and remain subject to the standard string bounds.
SAFE_TRADE_FIELD_NAMES = (
    "BrokerID",
    "InvestorID",
    "UserID",
    "OrderRef",
    "ExchangeID",
    "TradeID",
    "Direction",
    "OrderSysID",
    "ParticipantID",
    "ClientID",
    "TradingRole",
    "OffsetFlag",
    "HedgeFlag",
    "Price",
    "Volume",
    "TradeDate",
    "TradeTime",
    "TradeType",
    "PriceSource",
    "TraderID",
    "OrderLocalID",
    "ClearingPartID",
    "BusinessUnit",
    "SequenceNo",
    "TradingDay",
    "SettlementID",
    "BrokerOrderSeq",
    "TradeSource",
    "InvestUnitID",
    "InstrumentID",
    "ExchangeInstID",
)
_SAFE_POSITION_FIELDS = (
    "InstrumentID",
    "ExchangeID",
    "TradingDay",
    "PositionDate",
    "YdPosition",
    "Position",
    "TodayPosition",
    "PosiDirection",
    "HedgeFlag",
)
_SAFE_INSTRUMENT_FIELDS = (
    "InstrumentID",
    "ExchangeID",
    "ExchangeInstID",
    "ProductID",
    "ProductClass",
    "DeliveryYear",
    "DeliveryMonth",
    "VolumeMultiple",
    "PriceTick",
    "CreateDate",
    "OpenDate",
    "ExpireDate",
    "StartDelivDate",
    "EndDelivDate",
    "IsTrading",
)
_SAFE_DEPTH_FIELDS = (
    "InstrumentID",
    "ExchangeID",
    "TradingDay",
    "ActionDay",
    "UpdateTime",
    "UpdateMillisec",
    "LastPrice",
    "Volume",
    "Turnover",
    "OpenInterest",
    "BidPrice1",
    "BidVolume1",
    "AskPrice1",
    "AskVolume1",
)
_SAFE_INSTRUMENT_STATUS_FIELDS = (
    "ExchangeID",
    "ExchangeInstID",
    "InstrumentID",
    "InstrumentStatus",
    "TradingSegmentSN",
    "EnterTime",
    "EnterReason",
)

# Exact return types in ctp_wrap.cpp getter wrappers for the safe fields below.
# SWIG_FromCharPtr produces str (or None for a null pointer), SWIG_From_char
# produces a one-character str, SWIG_From_int produces int, and
# SWIG_From_double produces float. In particular, bool is never accepted for
# an int or float even though Python subclasses bool from int.
SAFE_FIELD_KINDS: Mapping[str, str] = MappingProxyType(
    {
        **{
            name: "string"
            for name in (
                "ActionDay",
                "BrokerID",
                "BusinessUnit",
                "ClearingPartID",
                "ClientID",
                "CombHedgeFlag",
                "CombOffsetFlag",
                "CreateDate",
                "EndDelivDate",
                "EnterTime",
                "ExchangeID",
                "ExchangeInstID",
                "ExpireDate",
                "InstrumentID",
                "InvestUnitID",
                "InvestorID",
                "MaxOrderRef",
                "OpenDate",
                "OrderLocalID",
                "OrderRef",
                "OrderSysID",
                "ParticipantID",
                "ProductID",
                "StartDelivDate",
                "TradeDate",
                "TradeID",
                "TradeTime",
                "TraderID",
                "TradingDay",
                "UpdateTime",
                "UserID",
            )
        },
        **{
            name: "char"
            for name in (
                "ActionFlag",
                "Direction",
                "EnterReason",
                "HedgeFlag",
                "InstrumentStatus",
                "OffsetFlag",
                "OrderStatus",
                "OrderSubmitStatus",
                "PositionDate",
                "PosiDirection",
                "PriceSource",
                "ProductClass",
                "TradeSource",
                "TradeType",
                "TradingRole",
            )
        },
        **{
            name: "integer"
            for name in (
                "AskVolume1",
                "BidVolume1",
                "BrokerOrderSeq",
                "DeliveryMonth",
                "DeliveryYear",
                "ErrorID",
                "FrontID",
                "IsTrading",
                "NotifySequence",
                "OrderActionRef",
                "Position",
                "RequestID",
                "SequenceNo",
                "SessionID",
                "SettlementID",
                "TodayPosition",
                "TradingSegmentSN",
                "UpdateMillisec",
                "Volume",
                "VolumeMultiple",
                "VolumeTotal",
                "VolumeTotalOriginal",
                "VolumeTraded",
                "YdPosition",
            )
        },
        **{
            name: "float"
            for name in (
                "AskPrice1",
                "BidPrice1",
                "LastPrice",
                "LimitPrice",
                "OpenInterest",
                "Price",
                "PriceTick",
                "Turnover",
            )
        },
    }
)


_ARGUMENT_NAME_OVERRIDES = {
    "OnRspAuthenticate": "pRspAuthenticateField",
    "OnRspUserLogin": "pRspUserLogin",
    "OnRspUserAuthMethod": "pRspUserAuthMethod",
    "OnRspGenUserCaptcha": "pRspGenUserCaptcha",
    "OnRspGenUserText": "pRspGenUserText",
    "OnRspOrderInsert": "pInputOrder",
    "OnRspOrderAction": "pInputOrderAction",
    "OnRspExecOrderInsert": "pInputExecOrder",
    "OnRspExecOrderAction": "pInputExecOrderAction",
    "OnRspForQuoteInsert": "pInputForQuote",
    "OnRspQuoteInsert": "pInputQuote",
    "OnRspQuoteAction": "pInputQuoteAction",
    "OnRspBatchOrderAction": "pInputBatchOrderAction",
    "OnRspOptionSelfCloseInsert": "pInputOptionSelfClose",
    "OnRspOptionSelfCloseAction": "pInputOptionSelfCloseAction",
    "OnRspCombActionInsert": "pInputCombAction",
    "OnRspParkedOrderInsert": "pParkedOrder",
    "OnRspQryMaxOrderVolume": "pQryMaxOrderVolume",
    "OnRspQrySecAgentTradingAccount": "pTradingAccount",
    "OnRspQryClassifiedInstrument": "pInstrument",
    "OnRtnTradingNotice": "pTradingNoticeInfo",
    "OnRtnOpenAccountByBank": "pOpenAccount",
    "OnRtnCancelAccountByBank": "pCancelAccount",
    "OnRtnChangeAccountByBank": "pChangeAccount",
    "OnRspFromBankToFutureByFuture": "pReqTransfer",
    "OnRspFromFutureToBankByFuture": "pReqTransfer",
    "OnRspQueryBankAccountMoneyByFuture": "pReqQueryAccount",
    "OnErrRtnOrderInsert": "pInputOrder",
    "OnErrRtnExecOrderInsert": "pInputExecOrder",
    "OnErrRtnForQuoteInsert": "pInputForQuote",
    "OnErrRtnQuoteInsert": "pInputQuote",
    "OnErrRtnOptionSelfCloseInsert": "pInputOptionSelfClose",
    "OnErrRtnCombActionInsert": "pInputCombAction",
    "OnErrRtnBankToFutureByFuture": "pReqTransfer",
    "OnErrRtnFutureToBankByFuture": "pReqTransfer",
    "OnErrRtnRepealBankToFutureByFutureManual": "pReqRepeal",
    "OnErrRtnRepealFutureToBankByFutureManual": "pReqRepeal",
    "OnErrRtnQueryBankBalanceByFuture": "pReqQueryAccount",
    "OnRtnFromBankToFutureByBank": "pRspTransfer",
    "OnRtnFromFutureToBankByBank": "pRspTransfer",
    "OnRtnRepealFromBankToFutureByBank": "pRspRepeal",
    "OnRtnRepealFromFutureToBankByBank": "pRspRepeal",
    "OnRtnFromBankToFutureByFuture": "pRspTransfer",
    "OnRtnFromFutureToBankByFuture": "pRspTransfer",
    "OnRtnRepealFromBankToFutureByFutureManual": "pRspRepeal",
    "OnRtnRepealFromFutureToBankByFutureManual": "pRspRepeal",
    "OnRtnQueryBankBalanceByFuture": "pNotifyQueryAccount",
    "OnRtnRepealFromBankToFutureByFuture": "pRspRepeal",
    "OnRtnRepealFromFutureToBankByFuture": "pRspRepeal",
}


def _argument_names_for(name: str) -> tuple[str, ...]:
    if name == "OnFrontConnected":
        return ()
    if name in ("OnFrontDisconnected", "OnHeartBeatWarning"):
        return ("nReason" if name == "OnFrontDisconnected" else "nTimeLapse",)
    if name == "OnRspError":
        return ("pRspInfo", "nRequestID", "bIsLast")
    if name.startswith("OnRsp"):
        if name in _ARGUMENT_NAME_OVERRIDES:
            first = _ARGUMENT_NAME_OVERRIDES[name]
        elif name.startswith("OnRspQry"):
            first = "p" + name[len("OnRspQry") :]
        else:
            first = "p" + name[len("OnRsp") :]
        return (first, "pRspInfo", "nRequestID", "bIsLast")
    if name.startswith("OnErrRtn"):
        first = _ARGUMENT_NAME_OVERRIDES.get(name, "p" + name[len("OnErrRtn") :])
        return (first, "pRspInfo")
    if name.startswith("OnRtn"):
        first = _ARGUMENT_NAME_OVERRIDES.get(name, "p" + name[len("OnRtn") :])
        return (first,)
    raise RuntimeError(f"callback inventory lacks argument-name policy: {name}")


CALLBACK_ARGUMENT_NAMES = {
    name: _argument_names_for(name) for name in EXPECTED_TRADER_SPI_CALLBACK_NAMES
}


def _safe_fields_for(name: str) -> tuple[tuple[int, tuple[str, ...]], ...]:
    mapping: dict[int, tuple[str, ...]] = {}
    if name == "OnRspAuthenticate":
        mapping = {0: ("BrokerID", "UserID"), 1: _SAFE_RSP_INFO_FIELDS}
    elif name == "OnRspUserLogin":
        mapping = {
            0: ("BrokerID", "UserID", "TradingDay", "FrontID", "SessionID", "MaxOrderRef"),
            1: _SAFE_RSP_INFO_FIELDS,
        }
    elif name == "OnRtnOrder" or name == "OnRspQryOrder":
        mapping = {0: _SAFE_ORDER_FIELDS}
        if name.startswith("OnRsp"):
            mapping[1] = _SAFE_RSP_INFO_FIELDS
    elif name in ("OnRspOrderInsert", "OnErrRtnOrderInsert"):
        mapping = {0: _SAFE_INPUT_ORDER_FIELDS, 1: _SAFE_RSP_INFO_FIELDS}
    elif name == "OnRspOrderAction" or name == "OnErrRtnOrderAction":
        mapping = {
            0: (
                "BrokerID",
                "InvestorID",
                "UserID",
                "InstrumentID",
                "ExchangeID",
                "OrderRef",
                "OrderSysID",
                "RequestID",
                "OrderActionRef",
                "FrontID",
                "SessionID",
                "ActionFlag",
            ),
            1: _SAFE_RSP_INFO_FIELDS,
        }
    elif name == "OnRtnTrade" or name == "OnRspQryTrade":
        mapping = {0: SAFE_TRADE_FIELD_NAMES}
        if name.startswith("OnRsp"):
            mapping[1] = _SAFE_RSP_INFO_FIELDS
    elif name == "OnRspQryInvestorPosition":
        mapping = {0: _SAFE_POSITION_FIELDS, 1: _SAFE_RSP_INFO_FIELDS}
    elif name in ("OnRspQryInstrument", "OnRspQryClassifiedInstrument"):
        mapping = {0: _SAFE_INSTRUMENT_FIELDS, 1: _SAFE_RSP_INFO_FIELDS}
    elif name == "OnRspQryProduct":
        mapping = {0: ("ProductClass", "ExchangeID", "ProductID"), 1: _SAFE_RSP_INFO_FIELDS}
    elif name == "OnRspQryDepthMarketData":
        mapping = {0: _SAFE_DEPTH_FIELDS, 1: _SAFE_RSP_INFO_FIELDS}
    elif name == "OnRspError":
        mapping = {0: _SAFE_RSP_INFO_FIELDS}
    elif name == "OnRtnInstrumentStatus":
        mapping = {0: _SAFE_INSTRUMENT_STATUS_FIELDS}
    elif name.startswith("OnRsp") and name != "OnRspError":
        # Query, lifecycle, and unsupported response callbacks retain only a
        # numeric provider error code. ErrorMsg is intentionally never copied.
        response_info_slot = 1 if name != "OnRspError" else 0
        mapping = {response_info_slot: _SAFE_RSP_INFO_FIELDS}
    elif name.startswith("OnErrRtn"):
        mapping = {1: _SAFE_RSP_INFO_FIELDS}
    return tuple(sorted(mapping.items()))


def _required_fields_for(name: str) -> tuple[tuple[int, str], ...]:
    if name == "OnRspError":
        return ((0, "ErrorID"),)
    if name == "OnRspAuthenticate":
        return ((1, "ErrorID"),)
    if name == "OnRspUserLogin":
        return tuple(
            (0, field) for field in ("BrokerID", "UserID", "TradingDay", "FrontID", "SessionID")
        ) + ((1, "ErrorID"),)
    if name == "OnRtnOrder":
        return tuple(
            (0, field)
            for field in (
                "BrokerID",
                "InvestorID",
                "UserID",
                "InstrumentID",
                "ExchangeID",
                "OrderRef",
                "RequestID",
                "TradingDay",
            )
        )
    if name in ("OnRspOrderAction", "OnErrRtnOrderAction"):
        required = tuple(
            (0, field)
            for field in (
                "InstrumentID",
                "ExchangeID",
                "BrokerID",
                "InvestorID",
                "UserID",
                "OrderRef",
                "RequestID",
                "OrderActionRef",
                "FrontID",
                "SessionID",
            )
        )
        if name == "OnRspOrderAction":
            return required + ((1, "ErrorID"),)
        return required + ((1, "ErrorID"),)
    if name == "OnRspOrderInsert":
        return tuple(
            (0, field)
            for field in (
                "BrokerID",
                "InvestorID",
                "UserID",
                "InstrumentID",
                "ExchangeID",
                "OrderRef",
                "RequestID",
            )
        ) + ((1, "ErrorID"),)
    if name == "OnErrRtnOrderInsert":
        return tuple(
            (0, field)
            for field in (
                "BrokerID",
                "InvestorID",
                "UserID",
                "InstrumentID",
                "ExchangeID",
                "OrderRef",
                "RequestID",
            )
        ) + ((1, "ErrorID"),)
    if name == "OnRtnTrade":
        return tuple(
            (0, field)
            for field in (
                "InstrumentID",
                "ExchangeID",
                "BrokerID",
                "InvestorID",
                "UserID",
                "TradeID",
                "OrderRef",
                "TradeDate",
                "TradingDay",
                "SequenceNo",
                "Price",
                "Volume",
            )
        )
    return ()


def _scalar_argument_slots(name: str) -> tuple[int, ...]:
    if name == "OnFrontConnected":
        return ()
    if name == "OnFrontDisconnected" or name == "OnHeartBeatWarning":
        return (0,)
    if name == "OnRspError":
        return (1, 2)
    if name.startswith("OnRsp"):
        return (2, 3)
    return ()


def build_callback_spec(
    name: str,
    callback_class_enum: Any,
    spec_cls: Any,
) -> Any:
    if name in _PRE_LOGIN_NAMES:
        callback_class = callback_class_enum.PRE_LOGIN
    elif name in _ROUTEABLE_NAMES:
        callback_class = callback_class_enum.ROUTEABLE
    elif name in _LIFECYCLE_POISON_NAMES:
        callback_class = callback_class_enum.LIFECYCLE_POISON
    elif name in _CONDITIONAL_QUERY_ERROR_NAMES:
        callback_class = callback_class_enum.AUDIT_QUERY
    elif name in _AUDIT_INFORMATIONAL_NAMES:
        callback_class = callback_class_enum.AUDIT_INFORMATIONAL
    elif name in _AUDIT_QUERY_NAMES or name in _EXPLICIT_QUERY_AUDIT_NAMES:
        callback_class = callback_class_enum.AUDIT_QUERY
    elif name in _UNSUPPORTED_FINANCIAL_NAMES:
        callback_class = callback_class_enum.UNSUPPORTED_FINANCIAL
    else:
        raise RuntimeError(f"callback inventory has no explicit class: {name}")
    safe_fields = _safe_fields_for(name)
    argument_names = CALLBACK_ARGUMENT_NAMES[name]
    return spec_cls(
        callback_class=callback_class,
        argument_names=argument_names,
        expected_argument_count=len(argument_names),
        scalar_argument_slots=_scalar_argument_slots(name),
        safe_fields_by_slot=safe_fields,
        required_fields=_required_fields_for(name),
        active_phase_poison=name in _PRE_LOGIN_NAMES or name in _LIFECYCLE_POISON_NAMES,
        requires_active_query_match=name == "OnRspError",
    )
