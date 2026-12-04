#!/usr/bin/env python3
"""Check the production newest-frame queue with real CoreVideo lifetimes.

Synthetic NV12 bytes only; no window, screen capture, network or preferences.
"""
from pathlib import Path
import os
import re
import shlex
import subprocess
import tempfile

source = (Path(__file__).resolve().parents[1] / "src/main.c").read_text()

def function(name):
    match = re.search(r"^static (?:void|uint32_t) " + name + r"\([^;{]*\)\s*\{", source, re.M)
    assert match, name
    start, end, depth = match.start(), match.end(), 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end] + "\n"

fixture = r'''
#include <CoreVideo/CoreVideo.h>
#include "tb_dpcm.h"
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
struct app {
    CVPixelBufferRef pending_pixbuf;
    uint64_t decoded_frames, skipped_frames, frames, diagnostic_decoded;
    int have_video_frame;
    void *disp;
    char status_text[128];
};
static int presented, released, last_value, render_result;
static void tb_copy_i18n(char *dest,size_t cap,const char *key) { snprintf(dest,cap,"%s",key); }
static void tb_record_stream_dimensions(struct app *a,int w,int h) { (void)a;assert(w>0 && h>0); }
static int tb_disp_render_nv12(void *d,const uint8_t *y,int ys,const uint8_t *uv,int us,int w,int h) {
    (void)d;(void)ys;(void)uv;(void)us;(void)w;(void)h;
    if (render_result) return render_result;
    ++presented;last_value=y[0];return 0;
}
static int tb_disp_render_dpcm(void *d,const uint8_t *bytes,size_t size) {
    (void)d;(void)bytes;assert(size>=TB_DPCM_HEADER);
    if (render_result) return render_result;
    ++presented;last_value=200;return 0;
}
static void tb_video_diagnostics_decoded(struct app *a,int w,int h,int ys,int us) {
    assert(w>0 && h>0 && ys>=w && us>=w);++a->diagnostic_decoded;
}
static void release_bytes(void *context,const void *bytes,size_t size,size_t count,
                          const void *planes[]) {
    (void)bytes;(void)size;(void)count;(void)planes;
    free(context); ++released;
}
static CVPixelBufferRef frame(uint8_t value) {
    uint8_t *data=malloc(192);assert(data);
    memset(data,value,128);memset(data+128,128,64);
    void *planes[]={data,data+128};
    size_t widths[]={16,8},heights[]={8,4},strides[]={16,16};
    CVPixelBufferRef pb=NULL;
    assert(CVPixelBufferCreateWithPlanarBytes(NULL,16,8,
        kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,NULL,192,2,
        planes,widths,heights,strides,release_bytes,data,NULL,&pb)==kCVReturnSuccess);
    return pb;
}
'''
checks = r'''
int main(void) {
    struct app a={0};
    CVPixelBufferRef first=frame(32),second=frame(64);
    on_pixbuf(first,&a);CVPixelBufferRelease(first);
    assert(a.pending_pixbuf && released==0 && presented==0);
    on_pixbuf(second,&a);CVPixelBufferRelease(second);
    assert(a.decoded_frames==2 && a.skipped_frames==1 && released==1);
    present_pending_frame(&a);
    assert(presented==1 && last_value==64 && !a.pending_pixbuf && released==2);
    present_pending_frame(&a);assert(presented==1);
    CVPixelBufferRef old=frame(96);on_pixbuf(old,&a);CVPixelBufferRelease(old);
    drop_pending_frame(&a);
    assert(!a.pending_pixbuf && released==3);
    drop_pending_frame(&a);present_pending_frame(&a);
    assert(released==3 && presented==1);
    CVPixelBufferRef fresh=frame(112);on_pixbuf(fresh,&a);CVPixelBufferRelease(fresh);
    present_pending_frame(&a);
    assert(released==4 && presented==2 && last_value==112);
    on_pixbuf(NULL,&a);assert(a.decoded_frames==4 && !a.pending_pixbuf);
    /* A successfully displayed newer transport frame supersedes queued HEVC.
     * Invalid or failed replacements must leave the pending surface alive. */
    const uint64_t before_mixed_frames=a.frames;
    uint8_t raw[23]={1,0,0,0,2,0,0,0,2,0,0,0,2,0,0,0,2,180,180,180,180,128,128};
    CVPixelBufferRef before_raw=frame(120);on_pixbuf(before_raw,&a);CVPixelBufferRelease(before_raw);
    handle_raw_frame(&a,raw,17);
    assert(a.pending_pixbuf && released==4 && presented==2);
    render_result=-1;handle_raw_frame(&a,raw,sizeof raw);
    assert(a.pending_pixbuf && released==4 && presented==2 && a.frames==before_mixed_frames);
    render_result=0;handle_raw_frame(&a,raw,sizeof raw);
    assert(!a.pending_pixbuf && released==5 && presented==3 && last_value==180 && a.frames==before_mixed_frames+1);
    present_pending_frame(&a);assert(presented==3 && last_value==180);

    uint8_t dpcm[TB_DPCM_HEADER]={0};dpcm[4]=16;dpcm[8]=8;
    CVPixelBufferRef before_dpcm=frame(128);on_pixbuf(before_dpcm,&a);CVPixelBufferRelease(before_dpcm);
    handle_raw_dpcm(&a,NULL,0);
    assert(a.pending_pixbuf && released==5 && presented==3);
    render_result=-1;handle_raw_dpcm(&a,dpcm,sizeof dpcm);
    assert(a.pending_pixbuf && released==5 && presented==3 && a.frames==before_mixed_frames+1);
    render_result=0;handle_raw_dpcm(&a,dpcm,sizeof dpcm);
    assert(!a.pending_pixbuf && released==6 && presented==4 && last_value==200 && a.frames==before_mixed_frames+2);
    present_pending_frame(&a);assert(presented==4 && last_value==200);

    /* HEVC arriving after a transport replacement must still become newest. */
    CVPixelBufferRef after_dpcm=frame(224);on_pixbuf(after_dpcm,&a);CVPixelBufferRelease(after_dpcm);
    present_pending_frame(&a);
    assert(!a.pending_pixbuf && released==7 && presented==5 && last_value==224);
    /* Software decode can complete in the same drain as queued hardware.
     * Count decoded callbacks even if their upload fails, but never claim a
     * failed presentation or let an old queued surface cover newer pixels. */
    const uint64_t decoded_before=a.diagnostic_decoded;
    const uint64_t frames_before=a.frames;
    CVPixelBufferRef before_software=frame(64);on_pixbuf(before_software,&a);CVPixelBufferRelease(before_software);
    uint8_t software_y[128]={240},software_uv[64]={128};
    render_result=-1;on_frame(software_y,16,software_uv,16,16,8,&a);
    assert(a.pending_pixbuf && released==7 && a.frames==frames_before && last_value==224);
    render_result=0;on_frame(software_y,16,software_uv,16,16,8,&a);
    assert(!a.pending_pixbuf && released==8 && a.frames==frames_before+1 && last_value==240);
    present_pending_frame(&a);assert(last_value==240 && a.frames==frames_before+1);
    assert(a.diagnostic_decoded==decoded_before+3);
    assert(a.diagnostic_decoded==a.decoded_frames+2);
    puts("pending frames: only newest presented, source lifetime retained, stale/reset buffers released, reconnect and mixed HEVC/NV12/DPCM ordering recovered");
}
'''
with tempfile.TemporaryDirectory(prefix="tb-pending-frames-") as d:
    path = Path(d) / "pending.c"
    path.write_text(fixture + "".join(function(name) for name in
        ["drop_pending_frame", "present_nv12_frame", "on_frame", "on_pixbuf", "present_pending_frame",
         "tb_read_le32", "handle_raw_frame", "handle_raw_dpcm"]) + checks)
    binary = path.with_suffix("")
    command = shlex.split(os.environ.get("CC", "cc")) + [
        "-std=c11", "-Wall", "-Wextra", "-Werror", "-fsanitize=address,undefined",
        "-I" + str(Path(__file__).resolve().parents[3] / "TargetBridge-Shared/codec"),
        str(path), "-framework", "CoreVideo", "-framework", "CoreFoundation", "-o", str(binary)]
    subprocess.run(command, check=True)
    subprocess.run([str(binary)], check=True)
