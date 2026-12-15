// macOS timeline compositor. A graph belongs to ONE active asset (or one local
// effect), never to the whole movie. No cut files. stdout is a single I420 stream.
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#import <AVFoundation/AVFoundation.h>
// FFmpeg and AVFoundation both declare AVMediaType.
#define AVMediaType FFMediaType
extern "C" {
#include <libavfilter/avfilter.h>
#include <libavfilter/buffersink.h>
#include <libavfilter/buffersrc.h>
#include <libavutil/opt.h>
#include <libavutil/imgutils.h>
#undef AVMediaType
}
#include <algorithm>
#include <memory>
#include <vector>
#include <cmath>

static void require(bool ok, const char *message) {
    if (!ok) { fprintf(stderr, "metal export: %s\n", message); exit(2); }
}
static void check(int rc) {
    if (rc >= 0) return;
    char msg[AV_ERROR_MAX_STRING_SIZE];
    av_strerror(rc, msg, sizeof(msg));
    require(false, msg);
}

static const char *shader = R"metal(
#include <metal_stdlib>
using namespace metal;
struct Box { int W,H,w,h,x,y; };
// Each thread owns a 2x2 luma block and the corresponding chroma pair.
// Both images use limited-range planar YUV, straight alpha.
inline uchar over(uint a, uint b, uint opacity) {
    return uchar((a * (255 - opacity) + b * opacity + 127) / 255);
}
kernel void composite(device uchar *canvas [[buffer(0)]], const device uchar *src [[buffer(1)]],
                      constant Box &b [[buffer(2)]], uint2 pos [[thread_position_in_grid]]) {
    int u = int(pos.x)*2, v = int(pos.y)*2;
    int x = u + b.x, y = v + b.y;
    if(x<0 || y<0 || x>=b.W || y>=b.H || u>=b.w || v>=b.h) return;
    int n = b.w*b.h, N = b.W*b.H, cw = (b.w+1)/2, c = cw*((b.h+1)/2);
    int offset = n + 2*c;
    uint count=0, total=0;
    for(int j=0;j<2 && v+j<b.h && y+j<b.H;++j) for(int i=0;i<2 && u+i<b.w && x+i<b.W;++i) {
        int sp=(v+j)*b.w+u+i, dp=(y+j)*b.W+x+i;
        uint a=src[offset+sp];
        if(a) canvas[dp]=over(canvas[dp],src[sp],a);
        total+=a; ++count;
    }
    if(!total) return;
    int sc=(v/2)*cw+u/2+n, dc=(y/2)*(b.W/2)+x/2+N;
    canvas[dc]=over(canvas[dc],src[sc],total/count);
    canvas[dc+N/4]=over(canvas[dc+N/4],src[sc+c],total/count);
}
// Use the same two nearest-neighbour grids as the reference mosaic.
inline int sampleAt(int v,int length,int small) {
    int cell=((2*v+1)*small)/(2*length);
    return min(length-1,((2*cell+1)*length)/(2*small));
}
kernel void pixelate(device uchar *dst [[buffer(0)]], const device uchar *src [[buffer(1)]],
                     constant int *p [[buffer(2)]], uint2 id [[thread_position_in_grid]]) {
    int W=p[0],H=p[1],x=int(id.x)+p[2],y=int(id.y)+p[3];
    if(x>=p[4] || y>=p[5] || x>=W || y>=H)return;
    int bx=p[8],by=p[9],w=p[10],h=p[11];
    int sx=bx+sampleAt(x-bx,w,p[6]),sy=by+sampleAt(y-by,h,p[7]);
    dst[y*W+x]=src[sy*W+sx];
    if(((x-p[2])%2)==0 && ((y-p[3])%2)==0){
        int off=W*H, i=off+(y/2)*(W/2)+(x/2), j=off+(sy/2)*(W/2)+(sx/2);
        dst[i]=src[j]; dst[i+off/4]=src[j+off/4];
    }
}
// Scale the selected camera frame directly on the GPU. The crop is in scaled pixels.
inline float4 weights(float t){
    float q=t*t,r=q*t;
    return float4(-.5f*t+q-.5f*r,1.f-2.5f*q+1.5f*r,.5f*t+2.f*q-1.5f*r,-.5f*q+.5f*r);
}
inline uchar cameraSample(const device uchar* p,int stride,int step,int w,int h,float2 pt){
    int2 a=int2(floor(pt));
    float4 u=weights(pt.x-a.x),v=weights(pt.y-a.y);
    float sum=0.f;
    for(int j=0;j<4;j++){
        const device uchar *row=p+clamp(a.y+j-1,0,h-1)*stride;
        float4 line;
        for(int i=0;i<4;i++)line[i]=row[clamp(a.x+i-1,0,w-1)*step];
        sum+=v[j]*dot(line,u);
    }
    return uchar(clamp(round(sum),0.f,255.f));
}
kernel void camera(device uchar* dst [[buffer(0)]],const device uchar* p [[buffer(1)]],
                   constant int *b [[buffer(2)]],uint2 id [[thread_position_in_grid]]) {
    int W=b[0],H=b[1],w=b[2],h=b[3],x=id.x,y=id.y;
    float2 factor=float2(w,h)/float2(b[4],b[5]);
    float2 q=float2(x+b[6],y+b[7]);
    dst[y*W+x]=cameraSample(p,w,1,w,h,(q+.5f)*factor-.5f);
    if(!(x%2 || y%2)){
        float2 uv=(q+1.f)*factor*.5f-.5f;
        int index=W*H+(y/2)*(W/2)+x/2;
        dst[index]=cameraSample(p+w*h,w,2,w/2,h/2,uv);
        dst[index+W*H/4]=cameraSample(p+w*h+1,w,2,w/2,h/2,uv);
    }
}
)metal";

static int W,H;
static double fps;
static id<MTLDevice> gpu;
static id<MTLCommandQueue> queue;
static id<MTLComputePipelineState> blend;
static id<MTLBuffer> canvas,previous;
static id<MTLComputePipelineState> mosaic,camera;
static id<MTLCommandBuffer> command;
static void pixelate(NSArray *rect) {
    if(!command)command=[queue commandBuffer];
    int params[12]={W,H};
    for(int i=0;i<10;++i)params[i+2]=[rect[i] intValue];
    int w=params[4]-params[2],h=params[5]-params[3];
    if(w<=0 || h<=0)return;
    id<MTLBlitCommandEncoder> copy=[command blitCommandEncoder];
    [copy copyFromBuffer:canvas sourceOffset:0 toBuffer:previous destinationOffset:0 size:canvas.length];
    [copy endEncoding];
    id<MTLComputeCommandEncoder> enc=[command computeCommandEncoder];
    [enc setComputePipelineState:mosaic];
    [enc setBuffer:canvas offset:0 atIndex:0];
    [enc setBuffer:previous offset:0 atIndex:1];
    [enc setBytes:params length:sizeof(params) atIndex:2];
    [enc dispatchThreads:MTLSizeMake(w,h,1) threadsPerThreadgroup:MTLSizeMake(16,8,1)];
    [enc endEncoding];
}
static void flushGPU() {
    if (!command) return;
    [command commit];
    [command waitUntilCompleted];
    require(command.status == MTLCommandBufferStatusCompleted, "GPU failed");
    command=nil;
}

// AVAssetReader seeks only to this shot. Match the reference fps filter:
// after the trim, select the last sample whose rounded output timestamp is k.
struct Camera {
    AVAssetReader *reader=nil;
    AVAssetReaderTrackOutput *track=nil;
    CMSampleBufferRef next=nullptr;
    id<MTLBuffer> surface=nil;
    double first=-1,start,end;
    int params[8]={};
    Camera(NSDictionary *item) {
        NSArray *src=item[@"camera"];
        AVURLAsset *asset=[AVURLAsset URLAssetWithURL:[NSURL fileURLWithPath:src[0]] options:nil];
        AVAssetTrack *video=[[asset tracksWithMediaType:AVMediaTypeVideo] firstObject];
        require(video && CGAffineTransformIsIdentity(video.preferredTransform),"camera transform");
        reader=[[AVAssetReader alloc] initWithAsset:asset error:nil];
        track=[[AVAssetReaderTrackOutput alloc] initWithTrack:video outputSettings:
            @{(id)kCVPixelBufferPixelFormatTypeKey:@(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange)}];
        track.alwaysCopiesSampleData=NO;
        [reader addOutput:track];
        start=[src[1] doubleValue];end=[src[2] doubleValue];
        // Starting the reader inside a frame retimestamps that partial sample to
        // the range start. Seek just before the edit and trim on the source clock.
        double seek=std::max(0.,start-0.10);
        int scale=video.naturalTimeScale;
        require(scale>0,"camera time scale");
        start=round(start*scale)/scale;
        end=round(end*scale)/scale;
        reader.timeRange=CMTimeRangeMake(CMTimeMakeWithSeconds(seek,1000000),
                                        CMTimeMakeWithSeconds(end-seek,1000000));
        require([reader startReading],"cannot read camera");
        params[0]=W;params[1]=H;
        for(int i=0;i<4;++i)params[i+4]=[src[i+3] intValue];
    }
    ~Camera(){if(next)CFRelease(next);[reader cancelReading];}
    void draw(int k){
        CMSampleBufferRef use=nullptr;
        while(true){
            if(!next)next=[track copyNextSampleBuffer];
            if(!next){ require(reader.status!=AVAssetReaderStatusFailed,"camera failed");break; }
            double t=CMTimeGetSeconds(CMSampleBufferGetPresentationTimeStamp(next));
            if(t+1e-7<start){CFRelease(next);next=nullptr;continue;}
            if(first<0)first=t;
            if(t>=end || llround((t-first)*fps)>k)break;
            if(use)CFRelease(use);
            use=next;next=nullptr;
        }
        if(use){
            CVPixelBufferRef frame=CMSampleBufferGetImageBuffer(use);
            require(frame && CVPixelBufferGetPlaneCount(frame)==2,"camera format");
            int w=int(CVPixelBufferGetWidth(frame)),h=int(CVPixelBufferGetHeight(frame));
            require(!(w%2 || h%2),"chroma dimensions");
            if(!surface)surface=[gpu newBufferWithLength:w*h*3/2 options:MTLResourceStorageModeShared];
            require(surface && surface.length==w*h*3/2,"camera surface");
            params[2]=w;params[3]=h;
            require(CVPixelBufferLockBaseAddress(frame,kCVPixelBufferLock_ReadOnly)==0,"camera lock");
            auto dst=(uint8_t*)surface.contents;
            for(int i=0;i<2;i++){
                auto p=(uint8_t*)CVPixelBufferGetBaseAddressOfPlane(frame,i);
                auto stride=CVPixelBufferGetBytesPerRowOfPlane(frame,i);
                for(int y=0;y<(i?h/2:h);y++,dst+=w)memcpy(dst,p+stride*y,w);
            }
            CVPixelBufferUnlockBaseAddress(frame,kCVPixelBufferLock_ReadOnly);
            CFRelease(use);
        }
        require(surface,"camera is empty");
        command=[queue commandBuffer];
        id<MTLComputeCommandEncoder> enc=[command computeCommandEncoder];
        [enc setComputePipelineState:camera];
        [enc setBuffer:canvas offset:0 atIndex:0];
        [enc setBuffer:surface offset:0 atIndex:1];
        [enc setBytes:params length:sizeof(params) atIndex:2];
        [enc dispatchThreads:MTLSizeMake(W,H,1) threadsPerThreadgroup:MTLSizeMake(16,8,1)];
        [enc endEncoding];
    }
};

struct Input {
    AVFilterGraph *graph = avfilter_graph_alloc();
    AVFilterContext *sink=nullptr, *source=nullptr;
    AVFrame *current=av_frame_alloc(), *next=av_frame_alloc();
    bool eof=false, dirty=true;
    id<MTLBuffer> texture=nil;
    Input(NSDictionary *item) {
        require(graph && current && next, "allocation");
        graph->nb_threads=3;
        AVFilterInOut *in=nullptr, *out=nullptr;
        check(avfilter_graph_parse2(graph,[item[@"graph"] UTF8String],&in,&out));
        require(out && !out->next, "layer needs one output");
        check(avfilter_graph_create_filter(&sink,avfilter_get_by_name("buffersink"),"sink",nullptr,nullptr,graph));
        check(avfilter_link(out->filter_ctx,out->pad_idx,sink,0));
        if (in) {
            require(!in->next && [item[@"fx"] boolValue], "unexpected input");
            AVRational rate=av_d2q(fps,1000000);
            char args[256];
            snprintf(args,sizeof(args),"video_size=%dx%d:pix_fmt=yuv420p:time_base=%d/%d:pixel_aspect=1/1:frame_rate=%d/%d",
                     W,H,rate.den,rate.num,rate.num,rate.den);
            check(avfilter_graph_create_filter(&source,avfilter_get_by_name("buffer"),"below",args,nullptr,graph));
            check(avfilter_link(source,0,in->filter_ctx,in->pad_idx));
        }
        avfilter_inout_free(&in);
        avfilter_inout_free(&out);
        check(avfilter_graph_config(graph,nullptr));
    }
    ~Input(){av_frame_free(&current);av_frame_free(&next);avfilter_graph_free(&graph);}
    void read(AVFrame *f) {
        av_frame_unref(f);
        int rc=av_buffersink_get_frame(sink,f);
        if(rc==AVERROR_EOF) {eof=true;return;}
        check(rc);
    }
    void effect(int k) {
        flushGPU();
        AVFrame *f=av_frame_alloc();
        require(f,"effect frame");
        f->format=AV_PIX_FMT_YUV420P; f->width=W; f->height=H; f->pts=k;
        check(av_frame_get_buffer(f,32));
        uint8_t *p=(uint8_t*)canvas.contents;
        for(int i=0;i<3;++i){
            int w=i?W/2:W,h=i?H/2:H;
            for(int y=0;y<h;++y,p+=w)memcpy(f->data[i]+y*f->linesize[i],p,w);
        }
        check(av_buffersrc_add_frame_flags(source,f,AV_BUFFERSRC_FLAG_PUSH));
        av_frame_free(&f);
        read(current);
        require(!eof && current->width==W && current->height==H, "missing effect");
        copy(canvas,AV_PIX_FMT_YUV420P);
    }
    void advance(int k, bool timed) {
        if(!timed) {
            read(current);
            require(!eof,"missing base frame");
            return;
        }
        double target=k/fps;
        while(!eof) {
            if(!next->data[0])read(next);
            if(eof) break;
            if(next->pts*av_q2d(av_buffersink_get_time_base(sink))>target+1e-6 && current->data[0])break;
            av_frame_unref(current);
            av_frame_move_ref(current,next);
            dirty=true;
        }
        require(current->data[0],"missing active layer");
    }
    void copy(id<MTLBuffer> buf, AVPixelFormat fmt){
        require(current->format==fmt,"unexpected pixel format");
        check(av_image_copy_to_buffer((uint8_t*)buf.contents,(int)buf.length,current->data,current->linesize,
                                      fmt,current->width,current->height,1));
    }
    void draw(NSDictionary *item, int k) {
        if(source) { effect(k-[item[@"a"] intValue]); return; }
        bool base=[item[@"base"] boolValue];
        // A logo can span hundreds of shots. Read just its first picture:
        // advancing the loop to global k at every join is quadratic.
        bool still=[item[@"still"] boolValue];
        if(!still || !current->data[0])advance(k,!base && !still);
        int w=current->width,h=current->height;
        if(base){
            require(w==W && h==H, "base dimensions");
            copy(canvas, AV_PIX_FMT_YUV420P);
            return;
        }
        if(dirty){
            int size=av_image_get_buffer_size(AV_PIX_FMT_YUVA420P,w,h,1);
            require(size>0,"size");
            if(!texture || texture.length<size)
                texture=[gpu newBufferWithLength:size options:MTLResourceStorageModeShared];
            require(texture,"texture");
            copy(texture,AV_PIX_FMT_YUVA420P);
            dirty=false;
        }
        int x=[item[@"x"] intValue],y=[item[@"y"] intValue];
        if(item[@"boxW"]){
            x=int(x+([item[@"boxW"] intValue]-w)*0.5);
            y=int(y+([item[@"boxH"] intValue]-h)*0.5);
        }
        if(!item[@"odd"]){x&=~1;y&=~1;}
        if(!command) command=[queue commandBuffer];
        id<MTLComputeCommandEncoder> enc=[command computeCommandEncoder];
        [enc setComputePipelineState:blend];
        [enc setBuffer:canvas offset:0 atIndex:0];
        [enc setBuffer:texture offset:0 atIndex:1];
        int box[]={W,H,w,h,x,y};
        [enc setBytes:box length:sizeof(box) atIndex:2];
        [enc dispatchThreads:MTLSizeMake((w+1)/2,(h+1)/2,1) threadsPerThreadgroup:MTLSizeMake(16,8,1)];
        [enc endEncoding];
    }
};

int main(int argc, char **argv) {
    @autoreleasepool {
        require(argc==2,"manifest required");
        av_log_set_level(AV_LOG_ERROR);
        gpu=MTLCreateSystemDefaultDevice();
        require(gpu,"no Metal device");
        NSError *err=nil;
        id<MTLLibrary> lib=[gpu newLibraryWithSource:[NSString stringWithUTF8String:shader] options:nil error:&err];
        if(!lib)require(false,err.localizedDescription.UTF8String);
        blend=[gpu newComputePipelineStateWithFunction:[lib newFunctionWithName:@"composite"] error:&err];
        mosaic=[gpu newComputePipelineStateWithFunction:[lib newFunctionWithName:@"pixelate"] error:&err];
        camera=[gpu newComputePipelineStateWithFunction:[lib newFunctionWithName:@"camera"] error:&err];
        require(mosaic && camera,"camera and mosaic shaders");
        queue=[gpu newCommandQueue];
        require(blend && queue,"Metal unavailable");
        if(strcmp(argv[1],"--probe")==0)return 0;
        NSData *data=[NSData dataWithContentsOfFile:[NSString stringWithUTF8String:argv[1]]];
        NSDictionary *spec=[NSJSONSerialization JSONObjectWithData:data options:0 error:&err];
        W=[spec[@"width"] intValue]; H=[spec[@"height"] intValue]; fps=[spec[@"fps"] doubleValue];
        int frames=[spec[@"frames"] intValue];
        NSArray *layers=spec[@"layers"];
        require(W>0 && H>0 && !(W%2 || H%2) && frames>0 && fps>0, "invalid canvas");
        canvas=[gpu newBufferWithLength:W*H*3/2 options:MTLResourceStorageModeShared];
        previous=[gpu newBufferWithLength:canvas.length options:MTLResourceStorageModeShared];
        id<MTLBuffer> last=[gpu newBufferWithLength:canvas.length options:MTLResourceStorageModeShared];
        require(canvas && previous && last,"canvas allocation");
        dispatch_queue_t writer=dispatch_queue_create("export.writer",DISPATCH_QUEUE_SERIAL);
        std::vector<std::vector<int>> starts(frames),ends(frames+1);
        std::vector<std::unique_ptr<Input>> readers(layers.count);
        std::unique_ptr<Camera> shot;
        std::vector<int> active;
        for(int i=0;i<layers.count;++i) {
            int a=[layers[i][@"a"] intValue],b=[layers[i][@"b"] intValue];
            require(a>=0 && b<=frames && b>a,"invalid range");
            starts[a].push_back(i);ends[b].push_back(i);
        }
        int first=[spec[@"first"] intValue];
        require(first>=0 && first<frames, "empty selection");
        for(int k=first;k<frames;++k) @autoreleasepool {
            for(int i:ends[k]){
                readers[i].reset();
                if(layers[i][@"camera"])shot.reset();
                active.erase(std::remove(active.begin(),active.end(),i),active.end());
            }
            for(int i:starts[k])active.insert(std::lower_bound(active.begin(),active.end(),i),i);
            require(!active.empty() && [layers[active[0]][@"base"] boolValue],"no picture");
            bool hold=[layers[active[0]][@"hold"] boolValue];
            require(!hold || k>first,"hold without preceding frame");
            if(!hold) {
                for(int i:active) {
                    if(layers[i][@"camera"]){
                        if(!shot)shot=std::make_unique<Camera>(layers[i]);
                        shot->draw(k-[layers[i][@"a"] intValue]);
                        continue;
                    }
                    if(layers[i][@"rects"]) {
                        pixelate(layers[i][@"rects"][k-[layers[i][@"a"] intValue]]);
                        continue;
                    }
                    if(!readers[i])readers[i]=std::make_unique<Input>(layers[i]);
                    readers[i]->draw(layers[i],k);
                }
                flushGPU();
            }
            // The preceding picture can be sent to VideoToolbox while drawing.
            // Do not reuse its storage until the write has finished. A hold repeats
            // that same completed picture, including all overlays and masks.
            dispatch_sync(writer, ^{});
            if(!hold) {
                id<MTLBuffer> spare=last;
                last=canvas;
                canvas=spare;
            }
            dispatch_async(writer, ^{
                require(fwrite(last.contents,1,last.length,stdout)==last.length,"encoder closed");
            });
        }
        dispatch_sync(writer, ^{});
        fprintf(stderr,"Metal: %d frames\n",frames-first);
    }
}
