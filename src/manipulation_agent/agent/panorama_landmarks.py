"""Compare local features in the robot's own four RGB directions, allowing base yaw."""
from __future__ import annotations
import cv2
import numpy as np
from PIL import Image

# The feedback service handles one call at a time. Avoid 32 native workers per match.
cv2.setNumThreads(1)

DIRECTIONS=('front','right','back','left')
def descriptor(images, *, nfeatures=110, features_per_cell=3):
    detector=cv2.ORB_create(nfeatures=nfeatures,edgeThreshold=12,fastThreshold=14,patchSize=25)
    coords=[];features=[]
    for i,view in enumerate(DIRECTIONS):
        im=np.asarray(images[view].convert('L').resize((256,256),Image.Resampling.BILINEAR))
        points,desc=detector.detectAndCompute(im,None)
        if desc is None:continue
        cells={}
        for j in sorted(range(len(points)),key=lambda j:points[j].response,reverse=True):
            x,y=points[j].pt
            # Avoid the moving held object and the outer distorted image border.
            if not (12<=x<=244 and 17<=y<=218):continue
            bin_id=(int(x)//42,int(y)//43)
            if cells.get(bin_id,0)>=features_per_cell:continue
            cells[bin_id]=cells.get(bin_id,0)+1
            coords.append((90*i+np.degrees(np.arctan((x-128.)/128.)),y/256,i))
            features.append(desc[j])
    return np.asarray(coords,dtype=np.float32).reshape(-1,3),np.asarray(features,dtype=np.uint8).reshape(-1,32)

def matching_score(current,earlier):
    a,x=current;b,y=earlier
    if min(len(x),len(y))<12:return 0
    pairs=cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(x,y,k=2)
    good=[m for pair in pairs if len(pair)==2 for m,n in [pair] if m.distance<0.75*n.distance and m.distance<=48]
    if len(good)<12:return 0
    good.sort(key=lambda m:m.distance)
    keep=[];seen=set()
    for m in good:
        if m.trainIdx not in seen:
            seen.add(m.trainIdx);keep.append(m)
    q=a[[m.queryIdx for m in keep]]
    t=b[[m.trainIdx for m in keep]]
    bearing=(q[:,0]-t[:,0]+180.)%360.-180.
    even=np.abs(q[:,1]-t[:,1])<=.09
    if sum(even)<12:return 0
    bearing,q=bearing[even],q[even]
    bins=np.floor((bearing+180.)/12.).astype(int).clip(0,29)
    hist=np.bincount(bins,minlength=30)
    center=12.*np.argmax(hist+np.roll(hist,1)+np.roll(hist,-1))-174.
    coherent=np.abs((bearing-center+180.)%360.-180.)<=17.
    counts=np.bincount(q[coherent,2].astype(int),minlength=4)
    # Features on one facing wall cannot independently localize the robot.
    balanced=np.sort(counts)
    if balanced[-2]<4 or coherent.sum()<14:return 0
    return int(coherent.sum()+2*balanced[-2]+3*balanced[-3])
