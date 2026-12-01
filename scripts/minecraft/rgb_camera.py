"""Render and pick the same first-person camera rays from client-visible voxel packets."""
import base64
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

W, H = 440, 300
VIEWS = (("West",(-1,0)),("North",(0,-1)),("East",(1,0)),("South",(0,1)))
FONT=ImageFont.truetype("DejaVuSans.ttf",16)


@lru_cache(maxsize=256)
def texture(root, name, face):
    root=Path(root)
    if name in ("chest","trapped_chest"):
        atlas=Image.open(root/"entity/chest/normal.png").convert("RGB")
        box=(14,0,28,14) if face==1 else (14,14,28,24)
        tile=atlas.crop(box).resize((16,16),Image.NEAREST)
        if face!=1:
            draw=ImageDraw.Draw(tile);draw.line((0,5,15,5),fill=(66,39,17))
            draw.rectangle((7,4,8,7), fill=(180,178,169))
    else:
        aliases={"planks":"planks_oak","grass":"grass_top" if face==1 else "grass_side"}
        name=aliases.get(name,name)
        if name in ("furnace","lit_furnace"):
            name=("furnace_top" if face==1 else ("furnace_front_on" if name=="lit_furnace" else "furnace_front_off") if face==2 else "furnace_side")
        path=root/"blocks"/(name+".png")
        tile=Image.open(path if path.is_file() else root/"blocks/stone.png").convert("RGB").crop((0,0,16,16))
    return np.asarray(tile)


def rays(dx,dz,pitch=None):
    # Rectilinear eye camera, horizontal field of view 96 degrees, tilted down 24 degrees.
    slope=np.tan(np.deg2rad(48))
    u,v=np.meshgrid((2*(np.arange(W)+.5)/W-1)*slope,(1-2*(np.arange(H)+.5)/H)*slope*H/W)
    down=np.deg2rad(24) if pitch is None else -pitch
    c,s=np.cos(down),np.sin(down)
    return np.stack((dx*(c+v*s)-dz*u, -s+v*c, dz*(c+v*s)+dx*u),axis=-1).reshape(-1,3)


DIRECTIONS=[rays(*d) for _,d in VIEWS]


def scene(obs,root,anchor,*,player_views=False,recorded_front=False,player_aim=False):
    volume=np.frombuffer(base64.b64decode(obs["voxels"]),np.uint8).reshape(obs["shape"])
    origin=np.array(obs["origin"])
    bounds=np.array(volume.shape)
    eye=np.array(obs["eye"])-origin
    size=(W,H) if recorded_front else (2*W,2*H)
    canvas=Image.new("RGB",size)
    pick=np.full((size[1],size[0],3),-32768,np.int32)
    directions=DIRECTIONS
    labels=[name for name,_ in VIEWS]
    if recorded_front:
        heading=obs["yaw"]
        directions=[rays(-np.sin(heading),-np.cos(heading),obs["pitch"])]
        labels=["Front"]
    elif player_views:
        heading=obs['yaw']
        angles=[heading + offset for offset in (0,np.pi,np.pi/2,-np.pi/2)]
        directions=[rays(-np.sin(a),-np.cos(a)) for a in angles]
        if player_aim:
            directions[0] = rays(-np.sin(heading), -np.cos(heading), obs['pitch'])
        compass=('N','NW','W','SW','S','SE','E','NE')
        labels=[f'{view} {compass[round(a/(np.pi/4))%8]}' for view,a in
                zip(('front','back','left','right'),angles)]
    for k,ray in enumerate(directions):
        n=len(ray)
        cell=np.tile(np.floor(eye).astype(int),(n,1))
        step=np.sign(ray).astype(int)
        delta=1/np.maximum(np.abs(ray),1e-10)
        times=(np.where(step>0,cell+1-eye,eye-cell))*delta
        ids=np.arange(n)
        rgb=np.tile(np.array([145,190,234],dtype=np.uint8),(n,1))
        hits=np.full((n,3),-32768,np.int32)
        for _ in range(64):
            if not len(ids): break
            axis=times.argmin(axis=1)
            ii=np.arange(len(ids))
            t=times[ii,axis].copy()
            cell[ii,axis]+=step[ids,axis]
            times[ii,axis]+=delta[ids,axis]
            keep=((cell>=0)&(cell<bounds)).all(axis=1)
            values=volume[tuple(cell.clip(0,bounds-1).T)]
            seen=keep & (values>0)
            if np.any(seen):
                loc=ids[seen]; pos=eye+t[seen,None]*ray[loc]
                a=axis[seen]; v=values[seen]; current=cell[seen]+origin
                hits[loc]=current
                for typ in np.unique(v):
                    for side in np.unique(a[v==typ]):
                        use=(v==typ)&(a==side)
                        px=(np.floor(pos[use,2 if side==0 else 0]*16).astype(int)%16)
                        py=(np.floor((pos[use,2] if side==1 else -pos[use,1])*16).astype(int)%16)
                        tile=texture(str(root),obs["palette"][typ],side)
                        rgb[loc[use]]=tile[py,px]*(1,.96,.85)[side]
            live=keep & ~seen
            cell,times,ids=cell[live],times[live],ids[live]
        img=Image.fromarray(rgb.reshape(H,W,3))
        hits=hits.reshape(H,W,3)
        if anchor is not None:
            mask=(hits==anchor).all(axis=2)
            interior=mask & np.roll(mask,1,0) & np.roll(mask,-1,0) & np.roll(mask,1,1) & np.roll(mask,-1,1)
            img.paste((252,62,80),mask=Image.fromarray(((mask & ~interior)*255).astype('uint8')))
        draw=ImageDraw.Draw(img)
        caption_width=86 if player_views else 63
        draw.rectangle((0,0,caption_width-1,21),fill=(23,28,35));draw.text((3,1),labels[k],font=FONT,fill="white")
        hits[:22,:caption_width]=-32768
        x,y=(k%2)*W,(k//2)*H
        canvas.paste(img,(x,y));pick[y:y+H,x:x+W]=hits
    return canvas,pick


def gui(window,root):
    width,height=2*W,2*H
    img=Image.new("RGB",(width,height),(46,49,53));draw=ImageDraw.Draw(img)
    slots=np.full((height,width),-1,int)
    def group(title,items,top):
        draw.text((24,top),title,fill="white",font=FONT)
        for slot,col,row in items:
            x=25+col*93;y=top+25+row*53
            draw.rectangle((x,y,x+88,y+49),fill=(116,119,122),outline=(187,190,192),width=2)
            slots[y:y+50,x:x+89]=slot
            item=window['slots'][slot]
            if item:
                name=item['name']
                for sub in ('items','blocks'):
                    icon=Path(root)/sub/(name+'.png')
                    if icon.exists():
                        icon=Image.open(icon).convert('RGBA').resize((25,25),Image.NEAREST)
                        img.paste(icon,(x+4,y+3),icon);break
                draw.text((x+35,y+3),str(item['count']),fill='white',font=FONT)
                draw.text((x+3,y+31),name,fill='white')
    n=window['start']
    if n==3:
        for i,title in enumerate(('Input','Fuel','Output')):
            group(title,[(i,0,0)],5+i*80)
        bars=window.get('bars') or {}
        for top,label,key,total,color in ((60,'Fuel remaining','0','1',(224,143,50)),
                                           (140,'Smelting','2','3',(77,177,106))):
            if key in bars and bars.get(total,0)>0:
                fraction=max(0,min(1,bars[key]/bars[total]))
                draw.text((170,top),label,font=FONT,fill='white')
                draw.rectangle((315,top+2,475,top+16),outline='white')
                if fraction:
                    draw.rectangle((316,top+3,316+int(158*fraction),top+15),fill=color)
    else:
        group('Chest',[(i,i%9,i//9) for i in range(n)],5)
    group('Player inventory',[(i,(i-n)%9,(i-n)//9) for i in range(n,len(window['slots']))],320)
    if window.get('cursor'):
        draw.text((300,12),'Cursor: '+str(window['cursor']),font=FONT,fill='white')
    return img,slots


def pick_pixel(frame, point):
    if not isinstance(point,list) or len(point)!=2 or any(type(v) not in (int,float) or not 0<=v<=1 for v in point):
        raise ValueError("Expected normalized pixel [u,v] in [0,1]")
    h,w=frame.shape[:2]
    return frame[min(h-1,int(h*point[1])),min(w-1,int(w*point[0]))]
