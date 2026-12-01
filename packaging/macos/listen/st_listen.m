// st_listen — speech to text for ST-SoftwareTool's Claude tab (macOS).
//
//   st_listen [--locale en-US]          listen on the microphone until a pause, a line on
//                                       stdin (or stdin closing), or 90 s
//   st_listen --file speech.wav [...]   recognise a recording (for tests)
//   st_listen --version
//
// Prints one line per update:  READY:  PARTIAL:<text>  FINAL:<text>  ERROR:<message>
// Uses Apple's speech recognition, on-device when the Mac supports it. Its permissions
// (Microphone, Speech Recognition) are asked for by ST-SoftwareTool, the app it runs in.
#import <Foundation/Foundation.h>
#import <Speech/Speech.h>
#import <AVFoundation/AVFoundation.h>

static void emit(NSString *kind, NSString *text) {
    NSString *flat = [[text ?: @"" stringByReplacingOccurrencesOfString:@"\n" withString:@" "]
                      stringByReplacingOccurrencesOfString:@"\r" withString:@" "];
    printf("%s:%s\n", kind.UTF8String, flat.UTF8String);
    fflush(stdout);
}

static BOOL waitFor(dispatch_semaphore_t s, double seconds) {
    // keep the run loop turning while we wait (callbacks may need the main queue)
    NSDate *until = [NSDate dateWithTimeIntervalSinceNow:seconds];
    while ([until timeIntervalSinceNow] > 0) {
        if (dispatch_semaphore_wait(s, DISPATCH_TIME_NOW) == 0) return YES;
        [[NSRunLoop currentRunLoop] runMode:NSDefaultRunLoopMode
                                 beforeDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
    }
    return NO;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSString *localeId = nil, *file = nil;
        for (int i = 1; i < argc; i++) {
            NSString *a = @(argv[i]);
            if ([a isEqualToString:@"--version"]) { emit(@"VERSION", @"1"); return 0; }
            if ([a isEqualToString:@"--locale"] && i + 1 < argc) localeId = @(argv[++i]);
            else if ([a isEqualToString:@"--file"] && i + 1 < argc) file = @(argv[++i]);
        }
        SFSpeechRecognizer *rec = localeId.length
            ? [[SFSpeechRecognizer alloc] initWithLocale:[NSLocale localeWithLocaleIdentifier:localeId]]
            : [[SFSpeechRecognizer alloc] init];
        if (!rec) { emit(@"ERROR", @"Speech recognition does not support this language."); return 1; }
        rec.queue = [NSOperationQueue mainQueue];

        __block SFSpeechRecognizerAuthorizationStatus auth = SFSpeechRecognizerAuthorizationStatusNotDetermined;
        dispatch_semaphore_t authDone = dispatch_semaphore_create(0);
        [SFSpeechRecognizer requestAuthorization:^(SFSpeechRecognizerAuthorizationStatus status) {
            auth = status; dispatch_semaphore_signal(authDone);
        }];
        if (!waitFor(authDone, 120) || auth != SFSpeechRecognizerAuthorizationStatusAuthorized) {
            emit(@"ERROR", @"Speech Recognition is not allowed: System Settings › Privacy & Security › "
                           @"Speech Recognition › turn on ST-SoftwareTool.");
            return 2;
        }
        if (!rec.isAvailable) { emit(@"ERROR", @"Speech recognition is not available right now."); return 1; }

        __block BOOL done = NO, heard = NO;
        __block int code = 0;
        __block NSString *last = @"";
        __block NSDate *lastChange = [NSDate date];

        void (^handler)(SFSpeechRecognitionResult *, NSError *) = ^(SFSpeechRecognitionResult *result, NSError *error) {
            if (done) return;
            if (result) {
                NSString *t = result.bestTranscription.formattedString ?: @"";
                if (![t isEqualToString:last]) {
                    last = t; lastChange = [NSDate date]; heard = t.length > 0;
                    if (!result.isFinal && heard) emit(@"PARTIAL", t);
                }
                if (result.isFinal) {
                    if (t.length) emit(@"FINAL", t); else { emit(@"ERROR", @"Didn't hear anything."); code = 3; }
                    done = YES;
                }
            }
            if (error && !done) {
                if (heard) emit(@"FINAL", last);
                else { emit(@"ERROR", @"Didn't hear anything."); code = 3; }
                done = YES;
            }
        };

        if (file.length) {
            SFSpeechURLRecognitionRequest *req =
                [[SFSpeechURLRecognitionRequest alloc] initWithURL:[NSURL fileURLWithPath:file]];
            if (rec.supportsOnDeviceRecognition) req.requiresOnDeviceRecognition = YES;
            SFSpeechRecognitionTask *task = [rec recognitionTaskWithRequest:req resultHandler:handler];
            NSDate *until = [NSDate dateWithTimeIntervalSinceNow:60];
            while (!done && [until timeIntervalSinceNow] > 0)
                [[NSRunLoop currentRunLoop] runMode:NSDefaultRunLoopMode
                                         beforeDate:[NSDate dateWithTimeIntervalSinceNow:0.1]];
            if (!done) { [task cancel]; emit(@"ERROR", @"Timed out."); return 4; }
            return code;
        }

        // microphone
        __block BOOL micOK = NO;
        dispatch_semaphore_t micDone = dispatch_semaphore_create(0);
        [AVCaptureDevice requestAccessForMediaType:AVMediaTypeAudio completionHandler:^(BOOL granted) {
            micOK = granted; dispatch_semaphore_signal(micDone);
        }];
        if (!waitFor(micDone, 120) || !micOK) {
            emit(@"ERROR", @"The microphone is not allowed: System Settings › Privacy & Security › "
                           @"Microphone › turn on ST-SoftwareTool.");
            return 2;
        }
        AVAudioEngine *engine = [[AVAudioEngine alloc] init];
        AVAudioInputNode *input = engine.inputNode;
        SFSpeechAudioBufferRecognitionRequest *req = [[SFSpeechAudioBufferRecognitionRequest alloc] init];
        req.shouldReportPartialResults = YES;
        if (rec.supportsOnDeviceRecognition) req.requiresOnDeviceRecognition = YES;
        AVAudioFormat *format = [input outputFormatForBus:0];
        if (format.sampleRate <= 0) { emit(@"ERROR", @"No microphone found."); return 1; }
        [input installTapOnBus:0 bufferSize:1024 format:format
                         block:^(AVAudioPCMBuffer *buffer, AVAudioTime *when) { [req appendAudioPCMBuffer:buffer]; }];
        [engine prepare];
        NSError *err = nil;
        if (![engine startAndReturnError:&err]) {
            emit(@"ERROR", [@"Could not start the microphone: " stringByAppendingString:err.localizedDescription ?: @""]);
            return 1;
        }
        SFSpeechRecognitionTask *task = [rec recognitionTaskWithRequest:req resultHandler:handler];
        emit(@"READY", @"");

        __block BOOL stopAsked = NO;
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
            char line[64];
            fgets(line, sizeof line, stdin);            // a line, or stdin closing = stop
            dispatch_async(dispatch_get_main_queue(), ^{ stopAsked = YES; });
        });
        NSDate *start = [NSDate date], *ending = nil;
        while (!done) {
            [[NSRunLoop currentRunLoop] runMode:NSDefaultRunLoopMode
                                     beforeDate:[NSDate dateWithTimeIntervalSinceNow:0.1]];
            NSTimeInterval since = -[lastChange timeIntervalSinceNow], total = -[start timeIntervalSinceNow];
            BOOL finish = stopAsked || (heard && since > 1.6) || (!heard && total > 10) || total > 90;
            if (finish && !ending) {
                ending = [NSDate date];
                [engine stop];
                [input removeTapOnBus:0];
                [req endAudio];
            }
            if (ending && -[ending timeIntervalSinceNow] > 3 && !done) {   // the final result is late
                if (heard) emit(@"FINAL", last); else { emit(@"ERROR", @"Didn't hear anything."); code = 3; }
                done = YES;
                [task cancel];
            }
        }
        return code;
    }
}
