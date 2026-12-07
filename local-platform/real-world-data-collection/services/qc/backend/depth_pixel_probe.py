"""Read-only exact depth validation for the annotation click picker."""
from contextlib import closing
from internnav_sensor import raw_depth_mm, compressed_depth_mm


def probe(engine, sample_id, x, y):
    with engine.lock, closing(engine.db()) as db:
        row=db.execute('SELECT * FROM messages WHERE id=?',(sample_id,)).fetchone()
        if row is None:raise ValueError('depth sample not found')
        topic=db.execute('SELECT * FROM topics WHERE id=?',(row['topic_id'],)).fetchone()
        if topic['kind']!='depth':raise ValueError('sample is not a depth image')
        decoded,_=engine._message(db,row)
        depth=raw_depth_mm(decoded) if topic['type']=='sensor_msgs/msg/Image' else compressed_depth_mm(decoded)
    if not (0<=x<depth.shape[1] and 0<=y<depth.shape[0]):raise ValueError('depth pixel out of bounds')
    value=int(depth[y,x])
    return {'sample_id':sample_id,'x':x,'y':y,'depth_mm':value,'valid':value>0,
            'width':depth.shape[1],'height':depth.shape[0]}
