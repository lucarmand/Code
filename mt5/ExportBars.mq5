//+------------------------------------------------------------------+
//|                                                   ExportBars.mq5 |
//| Script: export your broker's history to CSV for the Sentinel     |
//| backtester.  Output: MQL5/Files/Sentinel/<SYMBOL>_<TF>.csv       |
//| Then: python -m sentinel.backtest --csv <file> --tz-offset-hours <printed offset> |
//+------------------------------------------------------------------+
#property script_show_inputs
#property version "1.00"

input string          InpSymbol = "";          // Symbol (blank = chart symbol)
input ENUM_TIMEFRAMES InpTF     = PERIOD_M15;  // Timeframe
input int             InpYears  = 5;           // Years of history

void OnStart()
{
   string sym = (InpSymbol == "") ? _Symbol : InpSymbol;
   int digits = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   datetime to = TimeCurrent();
   datetime from = to - (datetime)InpYears * 365 * 86400;
   MqlRates r[];
   int n = CopyRates(sym, InpTF, from, to, r);
   if(n <= 0)
   {
      PrintFormat("No data for %s (err %d). Open its chart, scroll back, and raise Tools > Options > Charts > Max bars.", sym, GetLastError());
      return;
   }
   string tf = StringSubstr(EnumToString(InpTF), 7);
   string name = "Sentinel\\" + sym + "_" + tf + ".csv";
   int h = FileOpen(name, FILE_WRITE | FILE_CSV | FILE_ANSI, ',');
   if(h == INVALID_HANDLE) { Print("Cannot create ", name, " err ", GetLastError()); return; }
   FileWrite(h, "time", "open", "high", "low", "close", "volume");
   for(int i = 0; i < n; i++)
   {
      string t = TimeToString(r[i].time, TIME_DATE | TIME_MINUTES);
      StringReplace(t, ".", "-");
      FileWrite(h, t, DoubleToString(r[i].open, digits), DoubleToString(r[i].high, digits),
                DoubleToString(r[i].low, digits), DoubleToString(r[i].close, digits), (string)r[i].tick_volume);
   }
   FileClose(h);
   int offset = (int)MathRound((double)(TimeTradeServer() - TimeGMT()) / 3600.0);
   PrintFormat("Exported %d bars %s -> MQL5/Files/%s  (first %s). Server time is UTC%+d today: use --tz-offset-hours %d "
               "(most FX brokers shift by 1h with US DST, so expect ~1h error on part of the data).",
               n, TimeToString(r[0].time), name, TimeToString(r[0].time), offset, offset);
}
