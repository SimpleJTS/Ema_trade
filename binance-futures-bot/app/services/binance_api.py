"""
币安API交易模块
处理所有与币安交易所的API交互
"""
import asyncio
import logging
from typing import Optional, Dict, List, Any
from decimal import Decimal, ROUND_DOWN
import httpx
import hmac
import hashlib
import time
from urllib.parse import urlencode

from binance.client import Client
from binance.exceptions import BinanceAPIException

from app.config import settings

logger = logging.getLogger(__name__)


class BinanceAPI:
    """币安期货API客户端"""

    BASE_URL = "https://fapi.binance.com"
    TESTNET_URL = "https://testnet.binancefuture.com"

    def __init__(self):
        self._exchange_info: Dict = {}
        self._symbol_info: Dict[str, Dict] = {}
        self._client: Optional[httpx.AsyncClient] = None
        self._binance_client: Optional[Client] = None

    def _get_binance_client(self) -> Client:
        """获取python-binance客户端（每次调用都创建新实例以获取最新配置）"""
        client = Client(self.api_key, self.api_secret)
        if settings.BINANCE_TESTNET:
            client.FUTURES_URL = self.TESTNET_URL
        return client
    
    @property
    def api_key(self) -> str:
        """动态获取API Key，支持运行时配置更新"""
        return settings.BINANCE_API_KEY
    
    @property
    def api_secret(self) -> str:
        """动态获取API Secret，支持运行时配置更新"""
        return settings.BINANCE_API_SECRET
    
    @property
    def base_url(self) -> str:
        """动态获取API基础URL，支持运行时切换测试网/主网"""
        return self.TESTNET_URL if settings.BINANCE_TESTNET else self.BASE_URL
    
    async def get_client(self) -> httpx.AsyncClient:
        """获取HTTP客户端"""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=30.0)
        return self._client
    
    async def close(self):
        """关闭客户端"""
        if self._client and not self._client.is_closed:
            await self._client.aclose()
    
    def _generate_signature(self, params: dict) -> str:
        """生成请求签名"""
        query_string = urlencode(params)
        signature = hmac.new(
            self.api_secret.encode('utf-8'),
            query_string.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()
        return signature
    
    def _get_headers(self) -> dict:
        """获取请求头"""
        return {
            "X-MBX-APIKEY": self.api_key,
            "Content-Type": "application/json"
        }
    
    async def _request(self, method: str, endpoint: str, params: dict = None, 
                       signed: bool = False) -> dict:
        """发送API请求"""
        client = await self.get_client()
        url = f"{self.base_url}{endpoint}"
        
        if params is None:
            params = {}
        
        if signed:
            params["timestamp"] = int(time.time() * 1000)
            params["signature"] = self._generate_signature(params)
        
        try:
            if method.upper() == "GET":
                response = await client.get(url, params=params, headers=self._get_headers())
            elif method.upper() == "POST":
                response = await client.post(url, params=params, headers=self._get_headers())
            elif method.upper() == "DELETE":
                response = await client.delete(url, params=params, headers=self._get_headers())
            else:
                raise ValueError(f"Unsupported method: {method}")
            
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP请求错误: 状态码={e.response.status_code}, 响应={e.response.text}")
            raise
        except Exception as e:
            logger.error(f"请求异常: {e}")
            raise
    
    async def get_exchange_info(self) -> dict:
        """获取交易所信息"""
        if not self._exchange_info:
            self._exchange_info = await self._request("GET", "/fapi/v1/exchangeInfo")
            # 缓存交易对信息
            for symbol_info in self._exchange_info.get("symbols", []):
                self._symbol_info[symbol_info["symbol"]] = symbol_info
        return self._exchange_info
    
    async def get_symbol_info(self, symbol: str) -> Optional[dict]:
        """获取交易对信息"""
        if not self._symbol_info:
            await self.get_exchange_info()
        return self._symbol_info.get(symbol)
    
    async def get_symbol_precision(self, symbol: str) -> dict:
        """获取交易对精度信息
        
        Returns:
            dict: {
                'price_precision': int,      # 价格小数位数
                'quantity_precision': int,   # 数量小数位数  
                'tick_size': str,            # 价格最小变动单位
                'step_size': str,            # 数量最小变动单位
                'min_qty': str,              # 最小下单数量
                'min_notional': str,         # 最小名义价值
            }
        """
        info = await self.get_symbol_info(symbol)
        if not info:
            logger.warning(f"[{symbol}] 未找到交易对信息，使用默认精度")
            return {
                'price_precision': 8,
                'quantity_precision': 8,
                'tick_size': '0.00000001',
                'step_size': '0.00000001',
                'min_qty': '0.001',
                'min_notional': '5',
            }
        
        result = {
            'price_precision': info.get("pricePrecision", 8),
            'quantity_precision': info.get("quantityPrecision", 8),
            'tick_size': '0.00000001',
            'step_size': '0.00000001',
            'min_qty': '0.001',
            'min_notional': '5',
        }
        
        # 从过滤器获取精确的精度信息
        for f in info.get("filters", []):
            filter_type = f.get("filterType")
            if filter_type == "PRICE_FILTER":
                result['tick_size'] = f.get("tickSize", result['tick_size'])
            elif filter_type == "LOT_SIZE":
                result['step_size'] = f.get("stepSize", result['step_size'])
                result['min_qty'] = f.get("minQty", result['min_qty'])
            elif filter_type == "MIN_NOTIONAL":
                result['min_notional'] = f.get("notional", result['min_notional'])
        
        logger.debug(f"[{symbol}] 精度信息: {result}")
        return result
    
    def round_step(self, value: float, step: str) -> Decimal:
        """按步长对齐数值（向下取整）
        
        Args:
            value: 原始数值
            step: 步长（如 "0.001", "0.00001"）
        
        Returns:
            对齐后的 Decimal 值
        """
        value_dec = Decimal(str(value))
        step_dec = Decimal(step)
        
        # 向下取整到步长的整数倍
        rounded = (value_dec / step_dec).to_integral_value(rounding=ROUND_DOWN) * step_dec
        return rounded
    
    def format_quantity(self, quantity: float, precision_info: dict) -> str:
        """格式化下单数量
        
        Args:
            quantity: 原始数量
            precision_info: get_symbol_precision 返回的精度信息
        
        Returns:
            格式化后的数量字符串
        """
        step_size = precision_info['step_size']
        rounded = self.round_step(quantity, step_size)
        
        # 计算小数位数
        if '.' in step_size:
            decimal_places = len(step_size.rstrip('0').split('.')[1]) if '.' in step_size.rstrip('0') else 0
        else:
            decimal_places = 0
        
        # 格式化为字符串，去除多余的0
        if decimal_places > 0:
            return f"{rounded:.{decimal_places}f}"
        else:
            return str(int(rounded))
    
    def format_price(self, price: float, precision_info: dict) -> str:
        """格式化下单价格
        
        Args:
            price: 原始价格
            precision_info: get_symbol_precision 返回的精度信息
        
        Returns:
            格式化后的价格字符串
        """
        tick_size = precision_info['tick_size']
        rounded = self.round_step(price, tick_size)
        
        # 使用 price_precision 来格式化
        precision = precision_info['price_precision']
        return f"{rounded:.{precision}f}".rstrip('0').rstrip('.')
    
    async def get_account_balance(self) -> Dict[str, float]:
        """获取账户余额"""
        result = await self._request("GET", "/fapi/v2/balance", signed=True)
        balances = {}
        for item in result:
            asset = item["asset"]
            balances[asset] = {
                "balance": float(item["balance"]),
                "available": float(item["availableBalance"]),
                "unrealized_pnl": float(item.get("crossUnPnl", 0))
            }
        return balances
    
    async def get_usdt_balance(self) -> float:
        """获取USDT可用余额"""
        balances = await self.get_account_balance()
        usdt_info = balances.get("USDT", {})
        return usdt_info.get("available", 0.0)
    
    async def set_leverage(self, symbol: str, leverage: int) -> dict:
        """设置杠杆"""
        params = {
            "symbol": symbol,
            "leverage": leverage
        }
        return await self._request("POST", "/fapi/v1/leverage", params, signed=True)
    
    async def set_margin_type(self, symbol: str, margin_type: str = "ISOLATED") -> dict:
        """设置保证金模式 (CROSSED/ISOLATED)"""
        params = {
            "symbol": symbol,
            "marginType": margin_type
        }
        try:
            return await self._request("POST", "/fapi/v1/marginType", params, signed=True)
        except httpx.HTTPStatusError as e:
            # 如果已经是该模式，忽略错误
            if "No need to change margin type" in str(e.response.text):
                return {"msg": "Already in this margin type"}
            raise
    
    async def get_position(self, symbol: str = None) -> List[dict]:
        """获取持仓信息"""
        params = {}
        if symbol:
            params["symbol"] = symbol
        result = await self._request("GET", "/fapi/v2/positionRisk", params, signed=True)
        # 只返回有持仓的
        return [p for p in result if float(p.get("positionAmt", 0)) != 0]
    
    async def get_current_price(self, symbol: str) -> float:
        """获取当前价格"""
        result = await self._request("GET", "/fapi/v1/ticker/price", {"symbol": symbol})
        return float(result["price"])
    
    async def get_klines(self, symbol: str, interval: str, limit: int = 200) -> List[list]:
        """获取K线数据"""
        params = {
            "symbol": symbol,
            "interval": interval,
            "limit": limit
        }
        return await self._request("GET", "/fapi/v1/klines", params)
    
    async def place_market_order(self, symbol: str, side: str, quantity: float, 
                                  reduce_only: bool = False) -> dict:
        """下市价单
        
        Args:
            symbol: 交易对
            side: BUY/SELL
            quantity: 数量
            reduce_only: 是否仅减仓
        """
        # 获取精度信息并格式化数量
        precision_info = await self.get_symbol_precision(symbol)
        formatted_qty = self.format_quantity(quantity, precision_info)
        
        if Decimal(formatted_qty) <= 0:
            raise ValueError(f"无效的下单数量: {quantity} -> {formatted_qty}")
        
        params = {
            "symbol": symbol,
            "side": side,
            "type": "MARKET",
            "quantity": formatted_qty
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        
        side_desc = "买入" if side == "BUY" else "卖出"
        reduce_desc = "(仅减仓)" if reduce_only else ""
        logger.info(f"[{symbol}] 提交市价单: {side_desc}{reduce_desc}, 数量={formatted_qty}")
        return await self._request("POST", "/fapi/v1/order", params, signed=True)
    
    async def place_stop_loss_order(self, symbol: str, side: str, quantity: float,
                                     stop_price: float, close_position: bool = False) -> dict:
        """下止损单（使用新的 Algo Order API 端点）

        注意：自2025年12月9日起，币安将条件单迁移到 Algo Service，
        必须使用 /fapi/v1/algoOrder 端点和 triggerPrice 参数。

        Args:
            symbol: 交易对
            side: BUY(空头止损)/SELL(多头止损)
            quantity: 数量
            stop_price: 触发价格
            close_position: 是否平全部仓位
        """
        side_desc = "买入止损" if side == "BUY" else "卖出止损"

        # 获取精度信息并格式化
        precision_info = await self.get_symbol_precision(symbol)
        formatted_price = self.format_price(stop_price, precision_info)
        formatted_qty = self.format_quantity(quantity, precision_info)

        try:
            # 使用新的 Algo Order API 端点
            params = {
                "symbol": symbol,
                "side": side,
                "type": "STOP_MARKET",
                "triggerPrice": formatted_price,  # 新API使用triggerPrice而非stopPrice
            }

            if close_position:
                params["closePosition"] = "true"
                logger.info(f"[{symbol}] 提交止损单(AlgoOrder): {side_desc}, 止损价={formatted_price}, 全仓平仓")
            else:
                params["quantity"] = formatted_qty
                params["reduceOnly"] = "true"
                logger.info(f"[{symbol}] 提交止损单(AlgoOrder): {side_desc}, 数量={formatted_qty}, 止损价={formatted_price}")

            order = await self._request("POST", "/fapi/v1/algoOrder", params, signed=True)

            # Algo订单返回algoId
            order_id = order.get('algoId') or order.get('orderId')
            logger.info(f"[{symbol}] 止损单挂单成功: {formatted_price} (algoId: {order_id})")
            return order

        except httpx.HTTPStatusError as e:
            error_msg = e.response.text if hasattr(e, 'response') else str(e)
            logger.error(f"[{symbol}] 止损单挂单失败(HTTP): {error_msg}")
            raise
        except Exception as e:
            logger.error(f"[{symbol}] 止损单挂单失败: {e}")
            raise
    
    async def cancel_order(self, symbol: str, order_id: str) -> dict:
        """取消订单（使用python-binance库）"""
        client = self._get_binance_client()
        try:
            result = client.futures_cancel_order(symbol=symbol, orderId=int(order_id))
            logger.info(f"[{symbol}] 取消订单成功: {order_id}")
            return result
        except BinanceAPIException as e:
            logger.error(f"[{symbol}] 取消订单失败: {e}")
            raise

    async def cancel_algo_order(self, symbol: str, algo_id: str) -> dict:
        """取消算法订单（使用python-binance库）"""
        client = self._get_binance_client()
        try:
            result = client.futures_cancel_algo_order(symbol=symbol, algoId=int(algo_id))
            logger.info(f"[{symbol}] 取消算法订单成功: {algo_id}")
            return result
        except BinanceAPIException as e:
            logger.error(f"[{symbol}] 取消算法订单失败: {e}")
            raise

    async def cancel_all_orders(self, symbol: str) -> dict:
        """取消某个交易对的所有订单（使用python-binance库）"""
        client = self._get_binance_client()
        try:
            result = client.futures_cancel_all_open_orders(symbol=symbol)
            logger.info(f"[{symbol}] 取消所有订单成功")
            return result
        except BinanceAPIException as e:
            logger.error(f"[{symbol}] 取消所有订单失败: {e}")
            raise
    
    async def get_open_algo_orders(self, symbol: str = None) -> List[dict]:
        """获取当前算法订单（Algo Orders，包括止损单等）
        
        Args:
            symbol: 交易对，如果为None则获取所有交易对的算法订单
            
        Returns:
            算法订单列表
        """
        client = self._get_binance_client()
        try:
            logger.debug(f"[{symbol or 'ALL'}] 正在查询算法订单...")
            if symbol:
                algo_orders = client.futures_get_open_algo_orders(symbol=symbol)
            else:
                algo_orders = client.futures_get_open_algo_orders()
            # 调试日志
            if algo_orders:
                order_types = [f"{o.get('type')}(ID:{o.get('algoId')})" for o in algo_orders]
                logger.info(f"[{symbol or 'ALL'}] 获取到{len(algo_orders)}个算法订单: {order_types}")
            else:
                logger.debug(f"[{symbol or 'ALL'}] 查询结果: 无算法订单")
            return algo_orders if algo_orders else []
        except BinanceAPIException as e:
            logger.error(f"[{symbol or 'ALL'}] 获取算法订单失败: {e}")
            raise
        except Exception as e:
            logger.error(f"[{symbol or 'ALL'}] 获取算法订单异常: {type(e).__name__}: {e}")
            raise
    
    async def get_open_orders(self, symbol: str = None) -> List[dict]:
        """获取当前挂单（包括普通订单和算法订单）
        
        Args:
            symbol: 交易对，如果为None则获取所有交易对的订单
            
        Returns:
            订单列表（包含普通订单和算法订单）
        """
        all_orders = []
        client = self._get_binance_client()
        
        try:
            # 1. 获取普通订单
            try:
                logger.debug(f"[{symbol or 'ALL'}] 正在查询普通挂单...")
                if symbol:
                    normal_orders = client.futures_get_open_orders(symbol=symbol)
                else:
                    normal_orders = client.futures_get_open_orders()
                if normal_orders:
                    all_orders.extend(normal_orders)
                    logger.debug(f"[{symbol or 'ALL'}] 获取到{len(normal_orders)}个普通订单")
            except BinanceAPIException as e:
                logger.warning(f"[{symbol or 'ALL'}] 获取普通订单失败: {e}")
            except Exception as e:
                logger.warning(f"[{symbol or 'ALL'}] 获取普通订单异常: {type(e).__name__}: {e}")
            
            # 2. 获取算法订单（使用新的API方法）
            try:
                logger.debug(f"[{symbol or 'ALL'}] 正在查询算法订单...")
                if symbol:
                    algo_orders = client.futures_get_open_algo_orders(symbol=symbol)
                else:
                    algo_orders = client.futures_get_open_algo_orders()
                if algo_orders:
                    all_orders.extend(algo_orders)
                    logger.debug(f"[{symbol or 'ALL'}] 获取到{len(algo_orders)}个算法订单")
            except BinanceAPIException as e:
                logger.warning(f"[{symbol or 'ALL'}] 获取算法订单失败: {e}")
            except Exception as e:
                logger.warning(f"[{symbol or 'ALL'}] 获取算法订单异常: {type(e).__name__}: {e}")
            
            # 调试日志
            if all_orders:
                order_types = []
                for o in all_orders:
                    order_id = o.get('algoId') or o.get('orderId', 'N/A')
                    order_type = o.get('orderType') or o.get('type', 'N/A')
                    order_types.append(f"{order_type}(ID:{order_id})")
                logger.info(f"[{symbol or 'ALL'}] 总共获取到{len(all_orders)}个挂单: {order_types}")
            else:
                logger.debug(f"[{symbol or 'ALL'}] 查询结果: 无挂单")
            
            return all_orders
        except Exception as e:
            logger.error(f"[{symbol or 'ALL'}] 获取挂单异常: {type(e).__name__}: {e}")
            raise
    
    async def get_24hr_ticker(self, symbol: str = None) -> List[dict]:
        """获取24小时价格变化统计
        
        Args:
            symbol: 交易对，如果不传则返回所有交易对
        
        Returns:
            List[dict]: 包含以下字段的列表:
                - symbol: 交易对
                - priceChange: 价格变化
                - priceChangePercent: 价格变化百分比
                - lastPrice: 最新价格
                - highPrice: 24小时最高价
                - lowPrice: 24小时最低价
                - volume: 24小时成交量
                - quoteVolume: 24小时成交额
        """
        params = {}
        if symbol:
            params["symbol"] = symbol
        result = await self._request("GET", "/fapi/v1/ticker/24hr", params)
        # 如果是单个symbol，返回的是dict，转为list
        if isinstance(result, dict):
            return [result]
        return result
    
    async def get_high_change_symbols(self, min_change_percent: float = 30.0) -> List[dict]:
        """获取24小时涨跌幅绝对值大于指定百分比的币种
        
        Args:
            min_change_percent: 最小涨跌幅绝对值（百分比），默认30
        
        Returns:
            List[dict]: 符合条件的币种列表，按涨跌幅绝对值降序排列
                包含字段: symbol, priceChangePercent, lastPrice, volume, quoteVolume
        """
        all_tickers = await self.get_24hr_ticker()
        
        # 筛选USDT永续合约且涨跌幅绝对值 >= min_change_percent 的币种
        high_change = []
        for ticker in all_tickers:
            symbol = ticker.get("symbol", "")
            # 只看USDT永续合约
            if not symbol.endswith("USDT"):
                continue
            
            try:
                change_percent = float(ticker.get("priceChangePercent", 0))
                if abs(change_percent) >= min_change_percent:
                    high_change.append({
                        "symbol": symbol,
                        "priceChangePercent": change_percent,
                        "lastPrice": float(ticker.get("lastPrice", 0)),
                        "highPrice": float(ticker.get("highPrice", 0)),
                        "lowPrice": float(ticker.get("lowPrice", 0)),
                        "volume": float(ticker.get("volume", 0)),
                        "quoteVolume": float(ticker.get("quoteVolume", 0)),
                    })
            except (ValueError, TypeError):
                continue
        
        # 按涨跌幅绝对值降序排列
        high_change.sort(key=lambda x: abs(x["priceChangePercent"]), reverse=True)

        logger.info(f"找到 {len(high_change)} 个涨跌幅绝对值 >= {min_change_percent}% 的币种")
        return high_change

    async def get_income_history(self, symbol: str = None, income_type: str = None,
                                  start_time: int = None, end_time: int = None,
                                  limit: int = 1000) -> List[dict]:
        """获取收益历史

        Args:
            symbol: 交易对（可选）
            income_type: 收入类型，如 REALIZED_PNL, COMMISSION, FUNDING_FEE 等
            start_time: 开始时间戳（毫秒）
            end_time: 结束时间戳（毫秒）
            limit: 返回数量，默认1000，最大1000

        Returns:
            List[dict]: 收益记录列表
                - symbol: 交易对
                - incomeType: 收入类型
                - income: 收入金额
                - asset: 资产类型
                - time: 时间戳
                - info: 备注信息
                - tranId: 交易ID
                - tradeId: 成交ID
        """
        params = {"limit": min(limit, 1000)}
        if symbol:
            params["symbol"] = symbol
        if income_type:
            params["incomeType"] = income_type
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time

        return await self._request("GET", "/fapi/v1/income", params, signed=True)

    async def get_all_income_history(self, symbol: str = None, income_type: str = None,
                                      start_time: int = None, end_time: int = None) -> List[dict]:
        """获取所有收益历史（自动分页+分段查询）

        由于API限制：
        1. 每次最多1000条
        2. startTime和endTime范围不能超过7天
        此方法会自动分段和分页获取所有数据
        """
        all_records = []

        # 7天的毫秒数
        seven_days_ms = 7 * 24 * 60 * 60 * 1000

        # 如果没有指定时间范围，使用默认值
        if end_time is None:
            import time
            end_time = int(time.time() * 1000)
        if start_time is None:
            start_time = end_time - seven_days_ms

        # 分段查询（每段最多7天）
        current_start = start_time
        while current_start < end_time:
            # 计算当前段的结束时间（最多7天）
            current_end = min(current_start + seven_days_ms, end_time)

            # 在当前时间段内分页查询
            segment_start = current_start
            while True:
                records = await self.get_income_history(
                    symbol=symbol,
                    income_type=income_type,
                    start_time=segment_start,
                    end_time=current_end,
                    limit=1000
                )

                if not records:
                    break

                all_records.extend(records)

                # 如果返回数量小于1000，说明当前段已经没有更多数据
                if len(records) < 1000:
                    break

                # 更新起始时间为最后一条记录的时间+1ms
                segment_start = records[-1]["time"] + 1

            # 移动到下一个7天段
            current_start = current_end

        # 按时间排序
        all_records.sort(key=lambda x: x.get("time", 0))
        return all_records

    async def get_user_trades(self, symbol: str, start_time: int = None,
                               end_time: int = None, limit: int = 1000) -> List[dict]:
        """获取用户成交历史

        Args:
            symbol: 交易对（必填）
            start_time: 开始时间戳（毫秒）
            end_time: 结束时间戳（毫秒）
            limit: 返回数量，默认1000，最大1000

        Returns:
            List[dict]: 成交记录列表
        """
        params = {
            "symbol": symbol,
            "limit": min(limit, 1000)
        }
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time

        return await self._request("GET", "/fapi/v1/userTrades", params, signed=True)
    
    async def calculate_order_quantity(self, symbol: str, leverage: int, 
                                        position_percent: float = None) -> float:
        """计算下单数量
        
        根据账户余额、杠杆和仓位比例计算下单数量
        """
        if position_percent is None:
            position_percent = settings.POSITION_SIZE_PERCENT
        
        # 获取精度信息
        precision_info = await self.get_symbol_precision(symbol)
        min_qty = Decimal(precision_info['min_qty'])
        min_notional = Decimal(precision_info['min_notional'])
        
        # 获取USDT余额
        usdt_balance = await self.get_usdt_balance()
        
        # 计算可用资金 (余额的position_percent%)
        available_funds = usdt_balance * (position_percent / 100)
        
        # 获取当前价格
        current_price = await self.get_current_price(symbol)
        
        if current_price <= 0:
            logger.error(f"[{symbol}] 无效的当前价格: {current_price}")
            return 0
        
        # 计算数量 (资金 * 杠杆 / 价格)
        quantity = (available_funds * leverage) / current_price
        
        # 按精度格式化
        formatted_qty = self.format_quantity(quantity, precision_info)
        quantity_dec = Decimal(formatted_qty)
        
        # 确保不小于最小数量
        if quantity_dec < min_qty:
            logger.warning(f"[{symbol}] 计算数量 {formatted_qty} 小于最小下单量 {min_qty}")
            return 0
        
        # 检查最小名义价值 (quantity * price >= min_notional)
        notional = quantity_dec * Decimal(str(current_price))
        if notional < min_notional:
            logger.warning(f"[{symbol}] 订单名义价值 {notional} 小于最小值 {min_notional}")
            return 0
        
        return float(quantity_dec)


# 全局实例
binance_api = BinanceAPI()
