# BOD UNLIMITED SHOP — Single-main.py package

## GitHub မှာတင်ရန်
1. ZIP ကို Extract လုပ်ပါ။
2. Extract လုပ်ပြီးရလာတဲ့ `BOD-UNLIMITED-SHOP-SINGLE-MAIN` folder ထဲက ဖိုင်/Folder အားလုံးကို GitHub repository root ထဲ Upload လုပ်ပါ။
3. GitHub root မှာ `main.py`, `requirements.txt`, `.env.example`, `frontend/index.html` ရှိရပါမယ်။

## Render Web Service
- Build Command: `pip install -r requirements.txt`
- Start Command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
- Root Directory: blank (repository root)

## Environment variables
`.env.example` ထဲက key တွေကို Render → Environment မှာ တစ်ခုချင်းထည့်ပါ။ `.env` ကို GitHub မတင်ပါနှင့်။ `BOT_TOKEN`, `API_ID`, `API_HASH`, `MONGO_URI`, `DB_NAME`, `OWNER_ID`, `ADMIN_IDS`, `OWNER_USERNAME`, `SPECIFIC_CONTROL_GROUP`, `WEBAPP_URL` တို့ကို ကိုယ့်တန်ဖိုးအစစ်တွေနဲ့ ဖြည့်ပါ။

## Telegram setup
- Shop အတွက် BotFather မှာ သီးခြား Bot တစ်ခုဖန်တီးပြီး token ထည့်ပါ။
- Bot ကို card photo storage group ထဲထည့်ပါ။
- Deploy ပြီးနောက် Owner account နဲ့ storage group ထဲမှာ `/bindstorage` တစ်ကြိမ်ပို့ပါ။
- Shop bot ကိုဖွင့်ပြီး `/start` နှိပ်ပါ။

## အရေးကြီးသော စစ်ဆေးချက်
ဒီ package က Shop ရဲ့ API, Bot, MongoDB, Mini App backend code ကို `main.py` တစ်ဖိုင်ထဲ ပေါင်းထားတာဖြစ်ပါတယ်။ Frontend `index.html` ကို သီးခြားထားရပါမယ်။

လက်ရှိရရှိထားတဲ့ ZIP ထဲမှာ မူရင်း Character Bot ရဲ့ ကြီးမားတဲ့ `main.py` မပါဘဲ Shop Bot ရဲ့ `bot/main.py` သာပါပါတယ်။ ထို့ကြောင့် Main Bot ရဲ့ `_star_shop_blocker()` နှင့် daily/weekly/lifetime/new-card စည်းမျဉ်းများကို အပြည့်အဝချိတ်ဆက်ပြီးပြီဟု မယူဆရပါ။ အဲဒီမူရင်း Character Bot `main.py` ကို ထပ်ပေးပြီးမှ exact rule integration နဲ့ purchase flow ကို အတည်ပြုရပါမယ်။ Live database ပေါ်မှာ မစမ်းသပ်ရသေးသဖြင့် production ဝယ်ယူမှုမဖွင့်မီ test database နဲ့ စမ်းသပ်ပါ။
