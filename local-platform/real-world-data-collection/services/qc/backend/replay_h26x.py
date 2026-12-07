"""Bounded CPU preview of recorded Annex-B access units, with exact sample PTS."""
import io,re
from fractions import Fraction

START=re.compile(b'\x00\x00\x01')

def codec_name(msg):
    fmt=str(getattr(msg,'format','')).lower().replace('.','')
    if fmt in ('h265','hevc'):return 'hevc'
    if fmt in ('h264','avc'):return 'h264'
    return None

def random_access(data,codec):
    nal=[data[m.end()] for m in START.finditer(data) if m.end()<len(data)]
    kinds={(x>>1)&63 if codec=='hevc' else x&31 for x in nal}
    return ({32,33,34}.issubset(kinds) and bool(kinds & set(range(16,22)))) if codec=='hevc' else {7,8,5}.issubset(kinds)

def preview(engine,db,topic,row,msg):
    import av
    from PIL import Image
    codec=codec_name(msg)
    cached=engine.images.get(row['id'])
    if cached is None:
        # Seek at most 300 messages/10 seconds. Never scan the entire recording
        # in response to a cursor request and never substitute a nearby frame.
        rows=db.execute('SELECT * FROM messages WHERE topic_id=? AND t_ns>=? AND (t_ns<? OR (t_ns=? AND id<=?)) ORDER BY t_ns DESC,id DESC LIMIT 300',
            (topic['id'],row['t_ns']-10_000_000_000,row['t_ns'],row['t_ns'],row['id'])).fetchall()
        packets=[];total=0
        for item in rows:
            decoded=msg if item['id']==row['id'] else engine._message(db,item)[0]
            data=bytes(decoded.data)
            if codec_name(decoded)!=codec:raise ValueError('video codec changed within seek window')
            total+=len(data)
            if total>32*1024*1024:raise ValueError('video preview seek exceeds byte limit')
            packets.append((item,data))
            if random_access(data,codec):break
        else:
            raise NotImplementedError('No complete video keyframe before this cursor within 10 seconds; move the cursor forward to the first recorded keyframe')
        decoder=av.CodecContext.create(codec,'r');decoder.thread_count=1
        def receive(frames):
            nonlocal cached
            for frame in frames:
                if frame.width*frame.height>16_777_216:raise ValueError('video dimensions exceed preview limit')
                if frame.pts!=row['id']:continue
                picture=frame.to_image();picture.thumbnail((960,720));out=io.BytesIO();picture.save(out,format='JPEG',quality=80)
                payload=out.getvalue();engine.images.put(frame.pts,payload)
                if frame.pts==row['id']:cached=payload
        def feed(item,data):
            packet=av.Packet(data);packet.pts=item['id'];packet.time_base=Fraction(1,1_000_000_000)
            receive(decoder.decode(packet))
        for item,data in reversed(packets):feed(item,data)
        if cached is None:
            # B-frames can require a few following access units for output.
            future=db.execute('SELECT * FROM messages WHERE topic_id=? AND (t_ns>? OR (t_ns=? AND id>?)) ORDER BY t_ns,id LIMIT 16',
                (topic['id'],row['t_ns'],row['t_ns'],row['id'])).fetchall()
            for item in future:
                decoded,_=engine._message(db,item);data=bytes(decoded.data);total+=len(data)
                if codec_name(decoded)!=codec or total>32*1024*1024:raise ValueError('invalid or excessive video lookahead')
                feed(item,data)
                if cached is not None:break
        if cached is None:receive(decoder.decode(None))
        if cached is None:raise ValueError('requested video sample did not decode; no substitute frame returned')
    with Image.open(io.BytesIO(cached)) as picture:width,height=picture.size
    return cached,{'preview_only':True,'encoding':codec,'kind':'image','width':width,'height':height,'sample_id':row['id'],'decoder':'PyAV CPU'}
