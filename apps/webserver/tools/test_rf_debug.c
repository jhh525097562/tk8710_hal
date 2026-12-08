#include "../src/rf_debug.c"
#include <assert.h>

int main(int argc, char **argv)
{
    assert(argc == 2);
    bool seen[80] = {0};
    for (int group = 1; group <= 10; ++group) {
        for (int channel = 1; channel <= 8; ++channel) {
            char input[256];
            snprintf(input, sizeof(input),
                "{\"mode\":\"normal\",\"group\":%d,\"channel\":%d,\"nwk_num\":1,"
                "\"tdd_num\":1,\"slot_cfg\":0,\"gps_enable\":0,"
                "\"rate_cfgs\":[{\"rate\":3,\"uplink_pkt\":2,\"downlink_pkt\":2}]}",
                group, channel);
            struct json_object *job = json_tokener_parse(input);
            NsConfigDown_t config = {0};
            assert(valid_job(job) && local_config(job, &config));
            assert((config.freq - 470308000) % 500000 == 0);
            unsigned index = (config.freq - 470308000) / 500000;
            assert(index < 80 && !seen[index]);
            seen[index] = true;
            if (group == 2 && channel == 3) assert(config.freq == 482808000);
            json_object_put(job);
        }
    }
    struct json_object *job = json_tokener_parse(
        "{\"mode\":\"scan\",\"start\":470000000,\"end\":510000000,\"step\":0,\"rounds\":10}");
    assert(valid_job(job));
    json_object_object_add(job, "rounds", json_object_new_int(11));
    assert(!valid_job(job));
    json_object_object_add(job, "rounds", json_object_new_int(1));
    json_object_object_add(job, "end", json_object_new_int(509999999));
    assert(!valid_job(job));
    json_object_put(job);
    double data[100][8][2] = {0};
    assert(parse_factors(argv[1], data) == 100);
    for (int i = 0; i < 100; ++i)
        for (int a = 0; a < 8; ++a)
            for (int k = 0; k < 2; ++k)
                assert(data[i][a][k] >= -4 && data[i][a][k] < 4);
    puts("RF debug channel, scan and ACM fixture checks passed");
}
