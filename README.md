# Telegram group auto-reply

## Supabase aur Render setup

1. [Supabase](https://supabase.com/dashboard) ke SQL Editor mein purane bot ke database ke liye [upgrade.sql](upgrade.sql) run karo. Agar naya database hai toh sirf [schema.sql](schema.sql) run karo.
2. Agar purani Render service par yahi Telegram session chal raha hai toh uski settings mein Git repository ko `flicktoon401-alt/Group-Massage-reply-Ads` par change karo. Agar nayi service bana rahe ho toh pehle purani service suspend karo. Ek hi session ki do copies saath mein mat chalao.
3. Nayi service ke liye [Render Dashboard](https://dashboard.render.com/) mein **New → Web Service** chuno. GitHub se repo select karo ya public URL `https://github.com/flicktoon401-alt/Group-Massage-reply-Ads.git` paste karo.
4. Neeche ki settings aur environment variables bharo. **Deploy Web Service** chuno. Existing service ke liye **Manual Deploy → Deploy latest commit** use kar sakte ho.

| Setting | Value |
| --- | --- |
| Branch | `main` |
| Runtime | Python 3 |
| Root Directory | Khaali rakho |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `python -u bot.py` |
| Health Check Path | `/` |

**Environment** mein `API_ID`, `API_HASH`, `SESSION_STRING`, `SUPABASE_URL` aur `SUPABASE_KEY` set karo. Existing bot ke liye purani values reuse kar sakte ho. `SUPABASE_KEY` mein usi project ki server-side `service_role` key lagti hai. Ye values GitHub mein kabhi upload mat karo. Render ka `PORT` automatically use hota hai.

[Render Free Web Service](https://render.com/docs/free) par 15 minute tak inbound traffic na aane par service sleep kar sakti hai. Is dauraan Telegram replies miss ho sakte hain. Hamesha active rehne ke liye always-on instance chuno.

## Deploy verify karo

Logs mein `Userbot started` dekho. Telegram Saved Messages mein `/ping` bhejo. Pong milne par neeche ke commands ek-ek karke bhejo. Example ka group aur reply apne hisaab se badlo.

```text
/addreplygroup @mera_group
/setreply Hello 👋 Aapka message mil gaya.
/replyon
/replystatus
```

## Ads aur auto-reply ka shared cooldown

Har group mein do sends ke beech kam se kam **30 seconds** ka gap rahega. Scheduled ad, auto-reply aur `/test` teeno yahi timer use karte hain. Agar 12:00:00 par ad gaya aur 12:00:05 par kisi ne message kiya, toh uska reply 12:00:30 ya uske baad jayega. Agar reply 12:00:30 par gaya toh agla ad 12:01:00 se pehle nahi jayega. Doosre groups ke timers alag hain.

- `/setreplyinterval 60` se ek hi group ke do auto-replies mein kam se kam 60 seconds ka gap rahega. Is beech ad shared 30-second gap ke baad ja sakta hai.
- `/setinterval 300` scheduled ads ka interval hai. Agar pehle 30 se kam set tha toh ab kam se kam 30 seconds lagenge. Busy group mein actual wait lamba ho sakta hai.
- Default reply interval 30 seconds hai. Purane setup par custom value save karne ke liye updated [upgrade.sql](upgrade.sql) ek baar Supabase SQL Editor mein run karo. Purani settings aur round progress safe rahengi.
- Bot start hone par pehle 30 seconds group sends rukte hain. Saved Messages commands chalti rahengi. Pending messages memory mein hain, isliye restart ya disconnect mein miss ho sakte hain. Telegram ka FloodWait ya slow mode wait ko aur badha sakta hai.

## Commands

| Command | Kaam |
| --- | --- |
| `/addreplygroup @group` | Joined group add karo. Private group ke liye numeric ID jaise `-1001234567890` use karo. Max 5 groups. |
| `/replygroups` | Group numbers, IDs aur round progress dekho. |
| `/setreply Apna message` | Sab selected groups ka reply set ya change karo. |
| `/setreplyinterval 30` | Auto-reply gap seconds mein set karo. Minimum 30. |
| `/setinterval 300` | Scheduled ad gap seconds mein set karo. Minimum 30. |
| `/replyon` | Auto-reply chalu karo. Shuru mein OFF hai. |
| `/replyoff` | Auto-reply roko. Current progress save rahegi. |
| `/replystatus` | Reply text, ON/OFF aur round progress dekho. |
| `/replyreset 1` | Group number 1 ka naya round shuru karo. Ab tak jin logon ko reply mila hai, woh naya target banenge. Agar kisi ko reply nahi mila toh purana target rahega. |
| `/removereplygroup 1` | Group 1 ko reply list se hatao aur uski progress clear karo. |
| `/replyhelp` | Auto-reply ke commands dekho. |

Group number ke liye pehle `/replygroups` dekho. Reset aur remove ke liye group ka exact numeric ID bhi de sakte ho. Scheduled posts ke purane `/on`, `/off`, `/setmsg`, `/addgroup` commands alag hain. Auto-reply groups ko auto-leave skip karta hai.

## Round kaise chalta hai

- Har selected group ka round alag hai. Sirf naye incoming group messages par original message ko reply milega. Apne messages, bots, anonymous/channel senders aur DMs skip honge.
- Group add karte waqt latest 100 messages se human senders ki list banti hai. Purane messages par koi reply nahi jayega. Agar list khaali ho to pehla round 2 alag users ko reply milne par complete hoga.
- Maan lo pehle A aur B active the. A ko ek reply milega, phir uske aur messages skip honge. Naya user C aaye toh use bhi ek reply milega. B ko reply milte hi naya round shuru hoga, jisme A, B aur C target honge.
- Koi purana user inactive ho toh round ruk sakta hai. Aise mein `/replyreset 1` use karo.
- Supabase mein reply text, group ID aur title, round number, last message ID aur round ke numeric user IDs store hote hain. Incoming message ka text store nahi hota. Agar successful reply ke turant baad database write fail ho, restart par us reply ka record kho sakta hai.
- Telegram FloodWait, group slow mode, permissions ya downtime mein messages skip ho sakte hain. Test ke liye apna ek group use karo jahan automated replies allowed hain.

Offline tests ke liye dependencies install karke `python -m unittest -v` chalao.
