//+------------------------------------------------------------------+
//|                                                   SentinelEA.mq5 |
//|  Gated trend-pullback EA:                                        |
//|  SCOUT -> ANALYST -> SKEPTIC -> RISK -> EXECUTOR, LOGGER on all  |
//|  No stage approves its own output. Kill switch on daily loss and |
//|  max drawdown. Hash-chained CSV journal (tamper-evident).        |
//+------------------------------------------------------------------+
#property copyright "Sentinel"
#property version   "1.00"
#property description "Risk-first trend-pullback EA. Starts in SIGNAL-ONLY mode until armed."

#include <Trade/Trade.mqh>

//=================== INPUTS ===================
input group "=== Safety (operator approval) ==="
input bool   InpArmTrading        = false;   // Arm trading (false = signal/log only)
input bool   InpAllowRealAccount  = false;   // Allow trading on a REAL account
input bool   InpResetHardHalt     = false;   // Operator: reset max-drawdown halt on load
input long   InpMagic             = 26120201;// Magic number

input group "=== Strategy ==="
input ENUM_TIMEFRAMES InpTF       = PERIOD_M15; // Signal timeframe
input int    InpEmaFast           = 20;
input int    InpEmaMid            = 50;
input int    InpEmaTrend          = 200;
input int    InpTrendSlopeBars    = 10;
input int    InpAdxLen            = 14;
input double InpAdxMin            = 20.0;
input int    InpAtrLen            = 14;
input int    InpPullbackBars      = 5;
input double InpStopBufferAtr     = 0.25;
input double InpMinStopAtr        = 0.75;
input double InpMaxStopAtr        = 3.0;
input double InpMaxExtensionAtr   = 1.5;
input double InpTargetR           = 2.0;
input double InpBreakevenR        = 1.0;
input double InpTrailStartR       = 1.5;
input double InpTrailAtr          = 2.5;
input int    InpMaxBarsInTrade    = 40;
input int    InpAtrRegimeLen      = 100;
input double InpAtrRegimeMin      = 0.6;
input double InpAtrRegimeMax      = 2.5;

input group "=== Risk (never inferred) ==="
input double InpRiskPct           = 0.5;   // Risk per trade, % equity
input double InpMaxDailyLossPct   = 2.0;   // Daily loss kill switch, %
input double InpMaxDrawdownPct    = 6.0;   // Max drawdown kill switch, %
input bool   InpTrailingDrawdown  = true;  // true = from equity high, false = from initial
input int    InpMaxOpenPositions  = 2;     // Account-wide, this magic
input int    InpMaxTradesPerDay   = 4;
input int    InpMaxConsecLosses   = 3;
input int    InpCooldownBars      = 8;
input double InpMinRewardRisk     = 1.5;   // After spread + commission
input double InpMaxSpreadPctStop  = 10.0;  // Spread as % of stop distance
input double InpCommissionPerLot  = 7.0;   // Round turn, account currency
input double InpMaxLots           = 5.0;
input int    InpMaxDataAgeSec     = 120;
input int    InpSlippagePoints    = 10;
input int    InpDailyResetHourUTC = 22;

input group "=== Session / News ==="
input string InpSessionUTC        = "07:00-16:30"; // HH:MM-HH:MM UTC (overnight allowed)
input bool   InpUseNewsFilter     = true;  // MT5 economic calendar, high impact (live only)
input int    InpNewsMinsBefore    = 15;
input int    InpNewsMinsAfter     = 15;
input bool   InpFlattenFriday     = true;
input int    InpFridayFlattenHourUTC = 20;

//=================== GLOBALS ===================
CTrade   trade;
int      hEmaF = INVALID_HANDLE, hEmaM = INVALID_HANDLE, hEmaT = INVALID_HANDLE, hAdx = INVALID_HANDLE;
datetime gLastBar = 0;
string   gAcct, gSym;
bool     gArmed = false;
string   gArmNote = "";
int      gJournal = INVALID_HANDLE;
string   gPrevHash = "GENESIS";
int      cSignals = 0, cBlocked = 0, cSkeptic = 0, cRisk = 0, cTraded = 0;
string   gLast = "-";

// data for the last closed bar (index 1), refreshed on each new bar
MqlRates gR[];
double   gAtr[];
double   gEf[], gEm[], gEt[], gAdx[];
bool     gDataOk = false;

//=================== STATE (GlobalVariables, survive restarts) ===================
double GVa(string k, double def) { string n = gAcct + k; return GlobalVariableCheck(n) ? GlobalVariableGet(n) : def; }
void   GVaSet(string k, double v) { GlobalVariableSet(gAcct + k, v); }
double GVs(string k, double def) { string n = gSym + k; return GlobalVariableCheck(n) ? GlobalVariableGet(n) : def; }
void   GVsSet(string k, double v) { GlobalVariableSet(gSym + k, v); }

//=================== LOGGER ===================
string Sha256Hex(const string s)
{
   uchar src[], key[], dst[];
   StringToCharArray(s, src, 0, StringLen(s), CP_ACP);
   ArrayResize(key, 0);
   if(CryptEncode(CRYPT_HASH_SHA256, src, key, dst) <= 0) return "";
   string h = "";
   for(int i = 0; i < ArraySize(dst); i++) h += StringFormat("%02x", dst[i]);
   return h;
}

string Clean(string s) { StringReplace(s, ",", ";"); StringReplace(s, "\n", " "); StringReplace(s, "\r", " "); return s; }

void OpenJournal()
{
   string name = "Sentinel\\journal_" + _Symbol + "_" + IntegerToString(InpMagic) + ".csv";
   gJournal = FileOpen(name, FILE_READ | FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_SHARE_READ);
   if(gJournal == INVALID_HANDLE) { Print("Sentinel: cannot open journal ", name, " err ", GetLastError()); return; }
   string last = "";
   while(!FileIsEnding(gJournal)) { string line = FileReadString(gJournal); if(StringLen(line) > 0) last = line; }
   if(StringLen(last) == 0 || StringFind(last, "time,") == 0)
   {
      if(FileSize(gJournal) == 0)
         FileWriteString(gJournal, "time,symbol,stage,decision,side,entry,stop,target,lots,detail,prev_hash,hash\r\n");
   }
   else
   {
      string parts[];
      int n = StringSplit(last, ',', parts);
      if(n >= 2) gPrevHash = parts[n - 1];
   }
   FileSeek(gJournal, 0, SEEK_END);
}

void Log(string stage, string decision, int side, double entry, double stop, double target, double lots, string detail)
{
   string sideS = side > 0 ? "LONG" : (side < 0 ? "SHORT" : "-");
   string payload = TimeToString(TimeGMT(), TIME_DATE | TIME_SECONDS) + "," + _Symbol + "," + stage + "," + decision + "," +
                    sideS + "," + DoubleToString(entry, _Digits) + "," + DoubleToString(stop, _Digits) + "," +
                    DoubleToString(target, _Digits) + "," + DoubleToString(lots, 2) + "," + Clean(detail);
   string h = Sha256Hex(gPrevHash + "|" + payload);
   if(gJournal != INVALID_HANDLE)
   {
      FileWriteString(gJournal, payload + "," + gPrevHash + "," + h + "\r\n");
      FileFlush(gJournal);
   }
   gPrevHash = h;
   gLast = TimeToString(TimeGMT(), TIME_MINUTES) + " " + sideS + " " + stage + " " + decision + ": " + detail;
   PrintFormat("Sentinel %s %s %s %s", stage, decision, sideS, detail);
}

//=================== HELPERS ===================
long DayKey() { return (long)((TimeGMT() - InpDailyResetHourUTC * 3600) / 86400); }

bool ParseHM(string s, int &mins)
{
   string p[];
   if(StringSplit(s, ':', p) != 2) return false;
   mins = (int)StringToInteger(p[0]) * 60 + (int)StringToInteger(p[1]);
   return true;
}

bool InSession()
{
   string p[];
   if(StringSplit(InpSessionUTC, '-', p) != 2) return false;
   int a, b;
   if(!ParseHM(p[0], a) || !ParseHM(p[1], b)) return false;
   MqlDateTime t; TimeToStruct(TimeGMT(), t);
   int m = t.hour * 60 + t.min;
   if(t.day_of_week == 0 || t.day_of_week == 6) return false;
   return (a <= b) ? (m >= a && m < b) : (m >= a || m < b);
}

string NewsBlock()
{
   if(!InpUseNewsFilter || MQLInfoInteger(MQL_TESTER)) return "";
   datetime now = TimeTradeServer();
   string curs[2];
   curs[0] = SymbolInfoString(_Symbol, SYMBOL_CURRENCY_BASE);
   curs[1] = SymbolInfoString(_Symbol, SYMBOL_CURRENCY_PROFIT);
   for(int c = 0; c < 2; c++)
   {
      if(c == 1 && curs[1] == curs[0]) break;
      MqlCalendarValue vals[];
      int n = CalendarValueHistory(vals, now - InpNewsMinsAfter * 60, now + InpNewsMinsBefore * 60, NULL, curs[c]);
      for(int i = 0; i < n; i++)
      {
         MqlCalendarEvent ev;
         if(CalendarEventById(vals[i].event_id, ev) && ev.importance == CALENDAR_IMPORTANCE_HIGH)
            return curs[c] + " " + ev.name + " @" + TimeToString(vals[i].time, TIME_MINUTES);
      }
   }
   return "";
}

double ValuePerPricePerLot()
{
   double tv = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE_LOSS);
   if(tv <= 0) tv = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   double ts = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   return (ts > 0) ? tv / ts : 0;
}

double NormPrice(double p)
{
   double ts = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   if(ts <= 0) return NormalizeDouble(p, _Digits);
   return NormalizeDouble(MathRound(p / ts) * ts, _Digits);
}

double FloorLots(double lots)
{
   double step = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   if(step <= 0) return 0;
   int d = (int)MathMax(0, MathCeil(-MathLog10(step) - 1e-9));
   return NormalizeDouble(MathFloor(lots / step + 1e-9) * step, d);
}

int CountOpen(bool thisSymbolOnly)
{
   int n = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic) continue;
      if(thisSymbolOnly && PositionGetString(POSITION_SYMBOL) != _Symbol) continue;
      n++;
   }
   return n;
}

double OpenRiskCash()
{
   double total = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic) continue;
      string sym = PositionGetString(POSITION_SYMBOL);
      double open = PositionGetDouble(POSITION_PRICE_OPEN), sl = PositionGetDouble(POSITION_SL);
      double vol = PositionGetDouble(POSITION_VOLUME);
      double ts = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE), tv = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE_LOSS);
      if(ts <= 0) continue;
      if(sl <= 0) { total += AccountInfoDouble(ACCOUNT_EQUITY); continue; }   // no stop = unlimited risk
      bool isLong = PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY;
      double d = isLong ? open - sl : sl - open;
      if(d > 0) total += d / ts * tv * vol;
   }
   return total;
}

void FlattenAll(string why)
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic) continue;
      if(!trade.PositionClose(t))
         Log("KILL", "CLOSE_FAILED", 0, 0, 0, 0, 0, "ticket " + (string)t + " rc " + (string)trade.ResultRetcode());
   }
   Log("KILL", "FLATTEN_ALL", 0, 0, 0, 0, 0, why);
}

//=================== RISK: account state + kill switch (every tick) ===================
void RiskUpdate()
{
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   double bal = AccountInfoDouble(ACCOUNT_BALANCE);
   if(GVa("init_eq", -1) < 0) { GVaSet("init_eq", eq); GVaSet("peak_eq", eq); }
   if((long)GVa("day_key", -1) != DayKey())
   {
      GVaSet("day_key", (double)DayKey());
      GVaSet("day_start", MathMax(bal, eq));
      GVaSet("trades_today", 0);
      GVaSet("daily_halt", 0);
   }
   if(eq > GVa("peak_eq", eq)) GVaSet("peak_eq", eq);

   double dayFloor = GVa("day_start", eq) * (1.0 - InpMaxDailyLossPct / 100.0);
   double ddBase   = InpTrailingDrawdown ? GVa("peak_eq", eq) : GVa("init_eq", eq);
   double ddFloor  = ddBase * (1.0 - InpMaxDrawdownPct / 100.0);

   if(eq <= ddFloor && GVa("hard_halt", 0) == 0)
   {
      GVaSet("hard_halt", 1);
      string why = StringFormat("MAX DRAWDOWN: equity %.2f <= %.2f", eq, ddFloor);
      FlattenAll(why);
      Alert("Sentinel KILL SWITCH: ", why, ". Trading halted until operator reset.");
      SendNotification("Sentinel KILL SWITCH: " + why);
   }
   else if(eq <= dayFloor && GVa("daily_halt", 0) == 0)
   {
      GVaSet("daily_halt", 1);
      string why = StringFormat("DAILY LOSS: equity %.2f <= %.2f", eq, dayFloor);
      FlattenAll(why);
      Alert("Sentinel KILL SWITCH: ", why, ". Halted until next trading day.");
      SendNotification("Sentinel KILL SWITCH: " + why);
   }
   // A halt set by another chart/instance: make sure our positions are flat.
   static datetime lastFlatten = 0;
   if((GVa("hard_halt", 0) != 0 || GVa("daily_halt", 0) != 0) && CountOpen(false) > 0 && TimeCurrent() - lastFlatten >= 30)
   { lastFlatten = TimeCurrent(); FlattenAll("halt active"); }

   if(InpFlattenFriday)
   {
      MqlDateTime t; TimeToStruct(TimeGMT(), t);
      static datetime lastFri = 0;
      if(t.day_of_week == 5 && t.hour >= InpFridayFlattenHourUTC && CountOpen(true) > 0 && TimeCurrent() - lastFri >= 30)
      { lastFri = TimeCurrent(); FlattenAll("Friday flatten"); }
   }
}

//=================== DATA ===================
bool LoadData()
{
   int need = MathMax(InpEmaTrend + InpTrendSlopeBars, InpAtrRegimeLen) + InpAtrLen * 20 + 10;
   ArraySetAsSeries(gR, true);
   if(CopyRates(_Symbol, InpTF, 0, need, gR) < need) return false;
   int nb = InpPullbackBars + 3;
   ArraySetAsSeries(gEf, true); ArraySetAsSeries(gEm, true); ArraySetAsSeries(gEt, true); ArraySetAsSeries(gAdx, true);
   if(CopyBuffer(hEmaF, 0, 0, nb, gEf) < nb) return false;
   if(CopyBuffer(hEmaM, 0, 0, nb, gEm) < nb) return false;
   if(CopyBuffer(hEmaT, 0, 0, InpTrendSlopeBars + 3, gEt) < InpTrendSlopeBars + 3) return false;
   if(CopyBuffer(hAdx, 0, 0, 3, gAdx) < 3) return false;

   // Wilder ATR (matches TradingView ta.atr), computed oldest -> newest, series-indexed output
   ArrayResize(gAtr, need); ArraySetAsSeries(gAtr, true); ArrayInitialize(gAtr, 0);
   double prevAtr = 0, sum = 0; int cnt = 0;
   for(int k = need - 1; k >= 0; k--)
   {
      double tr = (k == need - 1) ? gR[k].high - gR[k].low
                  : MathMax(gR[k].high - gR[k].low, MathMax(MathAbs(gR[k].high - gR[k + 1].close), MathAbs(gR[k].low - gR[k + 1].close)));
      if(cnt < InpAtrLen) { sum += tr; cnt++; if(cnt == InpAtrLen) { prevAtr = sum / InpAtrLen; gAtr[k] = prevAtr; } }
      else { prevAtr = (prevAtr * (InpAtrLen - 1) + tr) / InpAtrLen; gAtr[k] = prevAtr; }
   }
   return gAtr[1] > 0 && gAtr[InpAtrRegimeLen] > 0;
}

double AtrRatio()
{
   double s = 0;
   for(int k = 1; k <= InpAtrRegimeLen; k++) s += gAtr[k];
   return s > 0 ? gAtr[1] / (s / InpAtrRegimeLen) : 0;
}

//=================== SCOUT ===================
int Scout()
{
   if(gAdx[1] < InpAdxMin) return 0;
   double c = gR[1].close;
   bool up = c > gEt[1] && gEm[1] > gEt[1] && gEt[1] > gEt[1 + InpTrendSlopeBars];
   bool dn = c < gEt[1] && gEm[1] < gEt[1] && gEt[1] < gEt[1 + InpTrendSlopeBars];
   if(up)
   {
      bool touched = false, shallow = true;
      for(int j = 2; j <= InpPullbackBars + 1; j++)
      {
         if(gR[j].low <= gEf[j]) touched = true;
         if(gR[j].close <= gEm[j]) shallow = false;
      }
      if(touched && shallow && c > gR[2].high && c > gEf[1] && c > gR[1].open) return 1;
   }
   if(dn)
   {
      bool touched = false, shallow = true;
      for(int j = 2; j <= InpPullbackBars + 1; j++)
      {
         if(gR[j].high >= gEf[j]) touched = true;
         if(gR[j].close >= gEm[j]) shallow = false;
      }
      if(touched && shallow && c < gR[2].low && c < gEf[1] && c < gR[1].open) return -1;
   }
   return 0;
}

//=================== PIPELINE ===================
void EvaluateSignal()
{
   int side = Scout();
   if(side == 0) return;
   cSignals++;

   // ---- ANALYST: build the plan ----
   double a = gAtr[1], entry = gR[1].close, stop, target, dist, ext;
   if(side > 0)
   {
      double lo = gR[1].low; for(int j = 2; j <= InpPullbackBars + 1; j++) lo = MathMin(lo, gR[j].low);
      dist = MathMax(entry - (lo - InpStopBufferAtr * a), InpMinStopAtr * a);
      stop = entry - dist; target = entry + InpTargetR * dist; ext = (entry - gEf[1]) / a;
   }
   else
   {
      double hi = gR[1].high; for(int j = 2; j <= InpPullbackBars + 1; j++) hi = MathMax(hi, gR[j].high);
      dist = MathMax((hi + InpStopBufferAtr * a) - entry, InpMinStopAtr * a);
      stop = entry + dist; target = entry - InpTargetR * dist; ext = (gEf[1] - entry) / a;
   }
   if(!(dist > 0) || !MathIsValidNumber(stop) || !MathIsValidNumber(target))
   { cBlocked++; Log("ANALYST", "BLOCKED", side, entry, stop, target, 0, "plan incomplete"); return; }
   Log("ANALYST", "PLAN", side, entry, stop, target, 0,
       StringFormat("ADX %.1f ATR %s ext %.2f", gAdx[1], DoubleToString(a, _Digits), ext));

   // ---- SKEPTIC: try to reject ----
   string why = "";
   MqlTick tk;
   double vpp = ValuePerPricePerLot();
   if(!SymbolInfoTick(_Symbol, tk))                                      why = "no tick data";
   else if(!TerminalInfoInteger(TERMINAL_CONNECTED))                     why = "terminal disconnected";
   else if((long)(TimeTradeServer() - tk.time) > InpMaxDataAgeSec && !MQLInfoInteger(MQL_TESTER))
                                                                         why = StringFormat("stale data %ds", (int)(TimeTradeServer() - tk.time));
   else if(!InSession())                                                 why = "outside session " + InpSessionUTC;
   else if(vpp <= 0)                                                     why = "no tick value";
   if(why == "")
   {
      string news = NewsBlock();
      double ratio = AtrRatio();
      double spread = tk.ask - tk.bid;
      double costPrice = spread + InpSlippagePoints * _Point + InpCommissionPerLot / vpp;
      double netRR = (MathAbs(target - entry) - costPrice) / (dist + costPrice);
      if(news != "")                                                     why = "news blackout " + news;
      else if(ratio < InpAtrRegimeMin || ratio > InpAtrRegimeMax)        why = StringFormat("volatility regime %.2f", ratio);
      else if(dist > InpMaxStopAtr * a)                                  why = StringFormat("stop %.2f ATR too wide", dist / a);
      else if(ext > InpMaxExtensionAtr)                                  why = StringFormat("chasing %.2f ATR", ext);
      else if(spread > InpMaxSpreadPctStop / 100.0 * dist)               why = StringFormat("spread %.0f%% of stop", 100 * spread / dist);
      else if(netRR < InpMinRewardRisk)                                  why = StringFormat("net R:R %.2f", netRR);
      else if(CountOpen(true) > 0)                                       why = "already exposed to " + _Symbol;
      else if(CountOpen(false) >= InpMaxOpenPositions)                   why = "max open positions";
   }
   if(why != "") { cSkeptic++; Log("SKEPTIC", "REJECTED", side, entry, stop, target, 0, why); return; }

   // ---- RISK: may reduce or block, never increase ----
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   if(GVa("hard_halt", 0) != 0)                                          why = "KILL SWITCH hard halt";
   else if(GVa("daily_halt", 0) != 0)                                    why = "KILL SWITCH daily halt";
   else if(GVa("trades_today", 0) >= InpMaxTradesPerDay)                 why = "max trades per day";
   else if(TimeCurrent() < (datetime)GVs("cooldown_until", 0))           why = "cooldown after losing streak";
   double lots = 0;
   if(why == "")
   {
      double costCash = (tk.ask - tk.bid + InpSlippagePoints * _Point) * vpp + InpCommissionPerLot;
      double lossPerLot = dist * vpp + costCash;
      double dayFloor = GVa("day_start", eq) * (1.0 - InpMaxDailyLossPct / 100.0);
      double ddFloor  = (InpTrailingDrawdown ? GVa("peak_eq", eq) : GVa("init_eq", eq)) * (1.0 - InpMaxDrawdownPct / 100.0);
      double room = MathMin(eq - dayFloor, eq - ddFloor) - OpenRiskCash();
      double budget = MathMin(eq * InpRiskPct / 100.0, 0.9 * room);
      if(budget <= 0) why = "no risk budget left before a limit";
      else
      {
         lots = FloorLots(budget / lossPerLot);
         lots = MathMin(lots, MathMin(InpMaxLots, SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX)));
         double margin = 0;
         ENUM_ORDER_TYPE ot = side > 0 ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
         double px = side > 0 ? tk.ask : tk.bid;
         double step = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
         while(lots >= SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN) && OrderCalcMargin(ot, _Symbol, lots, px, margin)
               && margin > 0.8 * AccountInfoDouble(ACCOUNT_MARGIN_FREE))
            lots = FloorLots(lots - step);
         if(lots < SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN)) why = "size below min lot (rounding up would exceed risk)";
      }
   }
   if(why != "") { cRisk++; Log("RISK", "REJECTED", side, entry, stop, target, lots, why); return; }
   Log("RISK", "APPROVED", side, entry, stop, target, lots, StringFormat("equity %.2f risk %.2f%%", eq, InpRiskPct));

   // ---- EXECUTOR: send exactly what was approved ----
   if(!gArmed) { Log("EXECUTOR", "SIGNAL_ONLY", side, entry, stop, target, lots, gArmNote); return; }
   double sl = NormPrice(stop), tp = NormPrice(target);
   double minDist = (double)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;
   double px = side > 0 ? tk.ask : tk.bid;
   if(MathAbs(px - sl) <= minDist || MathAbs(tp - px) <= minDist || (side > 0 ? sl >= px : sl <= px))
   { Log("EXECUTOR", "REFUSED", side, px, sl, tp, lots, "stops invalid vs current price/stops level"); return; }

   bool ok = side > 0 ? trade.Buy(lots, _Symbol, 0, sl, tp, "Sentinel")
                      : trade.Sell(lots, _Symbol, 0, sl, tp, "Sentinel");
   uint rc = trade.ResultRetcode();
   if(!ok || (rc != TRADE_RETCODE_DONE && rc != TRADE_RETCODE_PLACED && rc != TRADE_RETCODE_DONE_PARTIAL))
   { Log("EXECUTOR", "ORDER_FAILED", side, px, sl, tp, lots, "rc " + (string)rc + " " + trade.ResultRetcodeDescription()); return; }

   cTraded++;
   GVaSet("trades_today", GVa("trades_today", 0) + 1);
   // remember initial risk per position for R-based management
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong t = PositionGetTicket(i);
      if(t != 0 && PositionGetInteger(POSITION_MAGIC) == InpMagic && PositionGetString(POSITION_SYMBOL) == _Symbol)
         GVsSet("R_" + (string)t, dist);
   }
   Log("EXECUTOR", "ORDER_SENT", side, trade.ResultPrice(), sl, tp, lots, "deal " + (string)trade.ResultDeal());
}

//=================== MANAGEMENT (bar close) ===================
void ManagePositions()
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic || PositionGetString(POSITION_SYMBOL) != _Symbol) continue;
      bool isLong = PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY;
      double open = PositionGetDouble(POSITION_PRICE_OPEN), sl = PositionGetDouble(POSITION_SL), tp = PositionGetDouble(POSITION_TP);
      double R = GVs("R_" + (string)t, 0);
      if(R <= 0 && sl > 0) { R = MathAbs(open - sl); GVsSet("R_" + (string)t, R); }
      int bars = iBarShift(_Symbol, InpTF, (datetime)PositionGetInteger(POSITION_TIME));
      if(bars < 1) continue;   // entry bar not closed yet

      if(bars >= InpMaxBarsInTrade)
      {
         if(trade.PositionClose(t)) Log("MANAGE", "TIME_EXIT", isLong ? 1 : -1, open, sl, tp, 0, (string)bars + " bars");
         else Log("MANAGE", "CLOSE_FAILED", isLong ? 1 : -1, open, sl, tp, 0, "rc " + (string)trade.ResultRetcode());
         continue;
      }
      if(R <= 0) continue;
      double ext = isLong ? iHigh(_Symbol, InpTF, iHighest(_Symbol, InpTF, MODE_HIGH, bars, 1))
                          : iLow(_Symbol, InpTF, iLowest(_Symbol, InpTF, MODE_LOW, bars, 1));
      double newSL = (!isLong && sl == 0) ? DBL_MAX : sl;
      if(isLong)
      {
         double mfe = ext - open;
         if(mfe >= InpBreakevenR * R) newSL = MathMax(newSL, open);
         if(mfe >= InpTrailStartR * R) newSL = MathMax(newSL, ext - InpTrailAtr * gAtr[1]);
      }
      else
      {
         double mfe = open - ext;
         if(mfe >= InpBreakevenR * R) newSL = MathMin(newSL, open);
         if(mfe >= InpTrailStartR * R) newSL = MathMin(newSL, ext + InpTrailAtr * gAtr[1]);
      }
      if(newSL == DBL_MAX) continue;
      newSL = NormPrice(newSL);
      bool tighter = isLong ? newSL > sl + _Point / 2 : (sl == 0 || newSL < sl - _Point / 2);
      if(!tighter) continue;
      double minDist = (double)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;
      double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID), ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
      if(isLong ? newSL >= bid - minDist : newSL <= ask + minDist) continue;
      if(trade.PositionModify(t, newSL, tp)) Log("MANAGE", "STOP_TIGHTENED", isLong ? 1 : -1, open, newSL, tp, 0, "from " + DoubleToString(sl, _Digits));
      else Log("MANAGE", "MODIFY_FAILED", isLong ? 1 : -1, open, newSL, tp, 0, "rc " + (string)trade.ResultRetcode());
   }
}

//=================== PANEL ===================
void DrawPanel()
{
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   double ds = GVa("day_start", eq), pk = InpTrailingDrawdown ? GVa("peak_eq", eq) : GVa("init_eq", eq);
   string ks = GVa("hard_halt", 0) != 0 ? "HARD HALT (operator reset needed)" : (GVa("daily_halt", 0) != 0 ? "DAILY HALT" : "OFF");
   Comment(StringFormat(
      "SENTINEL v1.0   %s %s   MODE: %s\n"
      "Equity %.2f   Day P/L %.2f%% (limit -%.2f%%)   DD %.2f%% (limit %.2f%% %s)\n"
      "Kill switch: %s   Trades today %d/%d   Losing streak %d/%d\n"
      "Pipeline: signals %d | blocked %d | skeptic rejected %d | risk rejected %d | traded %d\n"
      "Last: %s",
      _Symbol, EnumToString(InpTF), gArmed ? "ARMED" : "SIGNAL-ONLY (" + gArmNote + ")",
      eq, ds > 0 ? (eq / ds - 1) * 100 : 0, InpMaxDailyLossPct, pk > 0 ? (1 - eq / pk) * 100 : 0, InpMaxDrawdownPct,
      InpTrailingDrawdown ? "trailing" : "static",
      ks, (int)GVa("trades_today", 0), InpMaxTradesPerDay, (int)GVs("consec", 0), InpMaxConsecLosses,
      cSignals, cBlocked, cSkeptic, cRisk, cTraded, gLast));
}

//=================== EVENTS ===================
int OnInit()
{
   if(InpRiskPct <= 0 || InpRiskPct > 2 || InpMaxDailyLossPct <= 0 || InpMaxDrawdownPct <= 0 ||
      InpRiskPct >= InpMaxDailyLossPct || InpTargetR <= 0 || InpPullbackBars < 1)
   { Print("Sentinel: invalid risk/strategy inputs"); return INIT_PARAMETERS_INCORRECT; }

   gAcct = "S" + IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN)) + "_" + IntegerToString(InpMagic) + "_";   // GV names max 63 chars
   gSym  = gAcct + _Symbol + "_";

   hEmaF = iMA(_Symbol, InpTF, InpEmaFast, 0, MODE_EMA, PRICE_CLOSE);
   hEmaM = iMA(_Symbol, InpTF, InpEmaMid, 0, MODE_EMA, PRICE_CLOSE);
   hEmaT = iMA(_Symbol, InpTF, InpEmaTrend, 0, MODE_EMA, PRICE_CLOSE);
   hAdx  = iADXWilder(_Symbol, InpTF, InpAdxLen);
   if(hEmaF == INVALID_HANDLE || hEmaM == INVALID_HANDLE || hEmaT == INVALID_HANDLE || hAdx == INVALID_HANDLE)
   { Print("Sentinel: indicator handle failed"); return INIT_FAILED; }

   trade.SetExpertMagicNumber(InpMagic);
   trade.SetDeviationInPoints(InpSlippagePoints);
   trade.SetTypeFillingBySymbol(_Symbol);

   // Operator approval: armed only if explicitly enabled, terminal/EA allowed, and account type permitted.
   bool isReal = AccountInfoInteger(ACCOUNT_TRADE_MODE) == ACCOUNT_TRADE_MODE_REAL;
   gArmed = InpArmTrading;
   if(!InpArmTrading)                                  gArmNote = "not armed";
   else if(isReal && !InpAllowRealAccount)             { gArmed = false; gArmNote = "REAL account locked"; }
   else if(!MQLInfoInteger(MQL_TRADE_ALLOWED))         { gArmed = false; gArmNote = "Algo Trading disabled"; }

   if(InpResetHardHalt)
   {
      double eq = AccountInfoDouble(ACCOUNT_EQUITY);
      GVaSet("hard_halt", 0); GVaSet("init_eq", eq); GVaSet("peak_eq", eq);
   }
   OpenJournal();
   Log("SYSTEM", "INIT", 0, 0, 0, 0, 0, StringFormat("armed=%s note=%s real=%s risk=%.2f%% daily=%.2f%% dd=%.2f%%",
       gArmed ? "yes" : "no", gArmNote, isReal ? "yes" : "no", InpRiskPct, InpMaxDailyLossPct, InpMaxDrawdownPct));
   if(InpResetHardHalt) Log("SYSTEM", "OPERATOR_RESET", 0, 0, 0, 0, 0, "hard halt reset; drawdown re-based");
   RiskUpdate();
   DrawPanel();
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   Log("SYSTEM", "DEINIT", 0, 0, 0, 0, 0, "reason " + (string)reason);
   if(gJournal != INVALID_HANDLE) FileClose(gJournal);
   IndicatorRelease(hEmaF); IndicatorRelease(hEmaM); IndicatorRelease(hEmaT); IndicatorRelease(hAdx);
   Comment("");
}

void OnTick()
{
   RiskUpdate();
   datetime bar = iTime(_Symbol, InpTF, 0);
   if(bar != 0 && bar != gLastBar)
   {
      gDataOk = LoadData();
      if(!gDataOk) Log("DATA", "BLOCKED", 0, 0, 0, 0, 0, "not enough history / indicators not ready");
      else
      {
         gLastBar = bar;     // only consume the bar once data was valid
         ManagePositions();
         if(GVa("hard_halt", 0) == 0 && GVa("daily_halt", 0) == 0) EvaluateSignal();
      }
   }
   DrawPanel();
}

void OnTradeTransaction(const MqlTradeTransaction &trans, const MqlTradeRequest &req, const MqlTradeResult &res)
{
   if(trans.type != TRADE_TRANSACTION_DEAL_ADD) return;
   if(!HistoryDealSelect(trans.deal)) return;
   if(HistoryDealGetInteger(trans.deal, DEAL_MAGIC) != InpMagic) return;
   if(HistoryDealGetString(trans.deal, DEAL_SYMBOL) != _Symbol) return;
   long entry = HistoryDealGetInteger(trans.deal, DEAL_ENTRY);
   if(entry != DEAL_ENTRY_OUT && entry != DEAL_ENTRY_OUT_BY) return;

   double pnl = HistoryDealGetDouble(trans.deal, DEAL_PROFIT) + HistoryDealGetDouble(trans.deal, DEAL_SWAP)
              + HistoryDealGetDouble(trans.deal, DEAL_COMMISSION);
   if(pnl < 0)
   {
      int c = (int)GVs("consec", 0) + 1;
      if(c >= InpMaxConsecLosses)
      {
         GVsSet("cooldown_until", (double)(TimeCurrent() + InpCooldownBars * PeriodSeconds(InpTF)));
         c = 0;
         Log("RISK", "COOLDOWN", 0, 0, 0, 0, 0, (string)InpMaxConsecLosses + " straight losses");
      }
      GVsSet("consec", c);
   }
   else GVsSet("consec", 0);
   GlobalVariableDel(gSym + "R_" + (string)HistoryDealGetInteger(trans.deal, DEAL_POSITION_ID));
   Log("LOGGER", "CLOSED", 0, HistoryDealGetDouble(trans.deal, DEAL_PRICE), 0, 0,
       HistoryDealGetDouble(trans.deal, DEAL_VOLUME), StringFormat("pnl %.2f", pnl));
}
//+------------------------------------------------------------------+
